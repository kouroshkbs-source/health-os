"""
WHOOP -> Notion sync.

Usage:
  python whoop_sync.py                  # fenetre glissante 7 jours
  python whoop_sync.py --days 30        # fenetre personnalisee
  python whoop_sync.py --backfill 180   # rattrapage d un trou
  python whoop_sync.py --reconcile 30   # compare WHOOP et Notion, n ecrit rien
  python whoop_sync.py --doctor         # diagnostic, n ecrit rien

PRINCIPES
---------
1. Idempotence. Chaque objet porte une `Source Key` (whoop:cycle:<id>,
   whoop:sleep:<uuid>, whoop:workout:<uuid>). On cherche, puis on met a jour
   ou on cree. Relancer le script dix fois ne cree jamais de doublon.

2. Fenetre glissante, pas de curseur. On relit systematiquement les 7 derniers
   jours au lieu de memoriser "j ai traite jusqu a telle date". Une panne de
   trois jours se repare toute seule au run suivant.

3. On ne reecrit que si WHOOP a change. `Source Updated At` est compare a
   l `updated_at` renvoye par l API. Sans ca, chaque run toucherait toutes les
   pages et tu ne pourrais plus distinguer une vraie correction d un passage
   du script.

4. Jamais de zero a la place d une absence. WHOOP distingue SCORED,
   PENDING_SCORE et UNSCORABLE. Une nuit non scoree laisse les champs vides
   et renseigne `Score State`, sinon tes moyennes seraient fausses.

5. Les dates sont calculees avec le `timezone_offset` fourni par WHOOP, jamais
   avec le fuseau de la machine qui execute le script.
"""

import argparse
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

import whoop_auth

# =============================================
# Config
# =============================================

WHOOP_API = "https://api.prod.whoop.com/developer/v2"

NOTION_API = "https://api.notion.com/v1"
NOTION_TOKEN = os.environ.get("NOTION_TOKEN", "")
NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Notion-Version": "2022-06-28",
    "Content-Type": "application/json",
}

JOURNAL_DB = os.environ.get("NOTION_JOURNAL_DB", "")
SLEEP_DB = os.environ.get("NOTION_SLEEP_DB", "")
ACTIVITIES_DB = os.environ.get("NOTION_ACTIVITIES_DB", "")


# L API Notion plafonne a ~3 requetes/seconde. On s impose une pause plutot
# que de se faire jeter en 429 au milieu d un backfill.
NOTION_PAUSE = 0.35

# Mapping sport WHOOP -> options existantes de ta base Activities.
SPORT_MAP = {
    "running": ("Running", "Running"),
    "walking": ("Walking", "Walking"),
    "cycling": ("Cycling", "Cycling"),
    "swimming": ("Swimming", "Other"),
    "weightlifting": ("Strength", "Strength Training"),
    "functional fitness": ("Hiit", "Hiit"),
    "hiit": ("Hiit", "Hiit"),
    "yoga": ("Yoga/Pilates", "Yoga"),
    "pilates": ("Yoga/Pilates", "Pilates"),
    "meditation": ("Meditation", "Meditation"),
    "hiking/rucking": ("Hiking", "Hiking"),
    "hiking": ("Hiking", "Hiking"),
    "rowing": ("Rowing", "Rowing"),
    "stairmaster": ("Stair Climbing", "Stair Stepper"),
    "soccer": ("Soccer", "Soccer"),
    "elliptical": ("Cardio", "Indoor Cardio"),
    "jogging": ("Running", "Running"),
    "stretching": ("Stretching", "Stretching"),
    "breathwork": ("Breathwork", "Breathwork"),
}


# =============================================
# Conversions d unites -- un seul endroit
# =============================================

def milli_to_min(ms):
    return round(ms / 60000, 1) if ms is not None else None


def kj_to_kcal(kj):
    return round(kj * 0.239006) if kj is not None else None


def m_to_km(m):
    return round(m / 1000, 2) if m is not None else None


def local_date(iso_utc, offset):
    """
    Date locale d un instant, en utilisant l offset fourni par WHOOP.

    Ne jamais remplacer par datetime.now() ou un fuseau code en dur : le
    runner GitHub tourne en UTC, et tu voyages.
    """
    if not iso_utc:
        return None
    dt = datetime.fromisoformat(iso_utc.replace("Z", "+00:00"))
    if offset and len(offset) >= 6:
        sign = -1 if offset[0] == "-" else 1
        shift = timedelta(hours=int(offset[1:3]), minutes=int(offset[4:6]))
        dt = dt + sign * shift
    return dt.date().isoformat()


# =============================================
# Notion
# =============================================

class NotionError(RuntimeError):
    pass


def notion(method, path, retries=5, **kwargs):
    """
    Appel Notion avec reessais.

    L API renvoie regulierement des 502/504 sans raison. Les operations qu on
    fait ici sont idempotentes (on cherche par Source Key avant d ecrire),
    donc reessayer est sans danger.
    """
    delay = 1.0
    last = None
    for attempt in range(retries):
        try:
            r = requests.request(method, f"{NOTION_API}{path}",
                                 headers=NOTION_HEADERS, timeout=30, **kwargs)
            if r.status_code == 429:
                wait = float(r.headers.get("Retry-After", delay))
                time.sleep(wait)
                delay *= 2
                continue
            if r.status_code >= 500:
                last = f"{r.status_code}: {r.text[:200]}"
                time.sleep(delay)
                delay *= 2
                continue
            if not r.ok:
                raise NotionError(f"Notion {method} {path} -> {r.status_code}: {r.text[:300]}")
            return r.json()
        except requests.RequestException as e:
            last = str(e)
            time.sleep(delay)
            delay *= 2
    raise NotionError(f"Notion {method} {path} injoignable apres {retries} essais : {last}")


def find_by_source_key(db_id, source_key):
    res = notion("POST", f"/databases/{db_id}/query", json={
        "filter": {"property": "Source Key", "rich_text": {"equals": source_key}},
        "page_size": 1,
    })
    return res["results"][0] if res["results"] else None


def find_journal_by_date(date_str):
    res = notion("POST", f"/databases/{JOURNAL_DB}/query", json={
        "filter": {"property": "Date", "date": {"equals": date_str}},
        "page_size": 1,
    })
    return res["results"][0] if res["results"] else None


def prop_updated_at(page):
    d = page["properties"].get("Source Updated At", {}).get("date")
    return d["start"] if d else None


def upsert(db_id, source_key, props, updated_at, extra_on_create=None):
    """
    Cree ou met a jour, en sautant l ecriture si WHOOP n a rien change.
    Retourne 'created', 'updated' ou 'skipped'.
    """
    page = find_by_source_key(db_id, source_key)

    if page:
        known = prop_updated_at(page)
        if known and updated_at and known >= updated_at:
            return "skipped"
        notion("PATCH", f"/pages/{page['id']}", json={"properties": props})
        time.sleep(NOTION_PAUSE)
        return "updated"

    if extra_on_create:
        props = {**extra_on_create, **props}
    notion("POST", "/pages", json={"parent": {"database_id": db_id}, "properties": props})
    time.sleep(NOTION_PAUSE)
    return "created"


def num(v):
    return {"number": v} if v is not None else {"number": None}


def txt(v):
    return {"rich_text": [{"text": {"content": str(v)}}] if v is not None else []}


def sel(v):
    return {"select": {"name": v} if v else None}


def dat(v):
    return {"date": {"start": v} if v else None}


# =============================================
# WHOOP
# =============================================

def whoop_get(token, path, params=None):
    r = requests.get(f"{WHOOP_API}{path}",
                     headers={"Authorization": f"Bearer {token}"},
                     params=params or {}, timeout=30)
    if r.status_code == 429:
        time.sleep(60)
        return whoop_get(token, path, params)
    r.raise_for_status()
    return r.json()


def whoop_collection(token, path, start, end):
    """Parcourt une collection paginee et renvoie tous les enregistrements."""
    out = []
    params = {"start": start, "end": end, "limit": 25}
    while True:
        page = whoop_get(token, path, params)
        out.extend(page.get("records", []))
        nxt = page.get("next_token")
        if not nxt:
            return out
        params["nextToken"] = nxt


# =============================================
# Sync : cycles + recovery -> Journal
# =============================================

def sync_cycles(token, start, end, stats):
    cycles = whoop_collection(token, "/cycle", start, end)
    recoveries = whoop_collection(token, "/recovery", start, end)
    rec_by_cycle = {r["cycle_id"]: r for r in recoveries}

    for c in cycles:
        offset = c.get("timezone_offset", "+00:00")
        day = local_date(c.get("start"), offset)
        if not day:
            continue

        score = c.get("score") or {}
        state = c.get("score_state")
        scored = state == "SCORED"

        props = {
            "Source Key": txt(f"whoop:cycle:{c['id']}"),
            "Provider": sel("whoop"),
            "Date": dat(day),
            "Score State": sel(state),
            "Source Updated At": dat(c.get("updated_at")),
            "Cycle Start": dat(c.get("start")),
            "Cycle End": dat(c.get("end")),
            "Strain": num(round(score["strain"], 2) if scored and score.get("strain") is not None else None),
            "Day Calories": num(kj_to_kcal(score.get("kilojoule")) if scored else None),
        }

        # Les pas viennent de WHOOP depuis le 23 septembre 2026 (champ
        # step_count sur le cycle, scope read:cycles). On n ecrit que
        # quand la valeur existe : les cycles anterieurs renvoient null,
        # et un num(None) effacerait les pas qu Apple Sante y avait mis.
        if c.get("step_count") is not None:
            props["Steps"] = num(c["step_count"])

        rec = rec_by_cycle.get(c["id"])
        if rec:
            rs = rec.get("score") or {}
            r_scored = rec.get("score_state") == "SCORED"
            # user_calibrating : WHOOP n a pas encore assez de donnees pour
            # un score fiable. On garde la valeur mais on ne la traite pas
            # comme acquise.
            props.update({
                "Recovery": num(rs.get("recovery_score") if r_scored else None),
                "HRV": num(round(rs["hrv_rmssd_milli"], 1) if r_scored and rs.get("hrv_rmssd_milli") else None),
                "Resting HR": num(rs.get("resting_heart_rate") if r_scored else None),
                "SpO2": num(round(rs["spo2_percentage"], 1) if r_scored and rs.get("spo2_percentage") else None),
                "Skin Temp": num(round(rs["skin_temp_celsius"], 1) if r_scored and rs.get("skin_temp_celsius") else None),
            })

        # Le Journal est indexe par date : une ligne peut deja exister,
        # creee par le sync YAZIO. On la retrouve par date avant de creer.
        existing = find_by_source_key(JOURNAL_DB, f"whoop:cycle:{c['id']}")
        if not existing:
            existing = find_journal_by_date(day)
            if existing:
                notion("PATCH", f"/pages/{existing['id']}", json={"properties": props})
                time.sleep(NOTION_PAUSE)
                stats["journal_updated"] += 1
                continue

        # Le cycle en cours n a pas de fin : ses pas montent encore. On lui
        # passe updated_at=None pour forcer l ecriture, sinon upsert() le
        # sauterait des que WHOOP cesse de bumper updated_at.
        stamp = None if not c.get("end") else c.get("updated_at")
        result = upsert(JOURNAL_DB, f"whoop:cycle:{c['id']}", props, stamp)
        stats[f"journal_{result}"] = stats.get(f"journal_{result}", 0) + 1


# =============================================
# Sync : sommeil -> Sleep Data (+ agregats Journal)
# =============================================

def journal_need(main):
    """Besoin total de la nuit principale, en minutes.

    Meme decomposition que dans Sleep Data : baseline + dette + charge
    recente + credit de sieste (negatif). WHOOP n expose aucun total, il
    faut le recomposer.

    Pourquoi le Journal en a besoin : sa colonne Sleep Debt porte la dette
    que WHOOP a FACTUREE a la nuit qui vient de finir, c est-a-dire le
    chiffre que l app affichait la veille au soir. La dette du soir a venir
    vaut un coefficient fois (besoin - dormi) de la nuit ecoulee — un calcul
    qui tient dans la ligne du jour meme, a condition que le besoin y
    figure. D ou ce champ.
    """
    need = (main or {}).get("sleep_needed") or {}
    total = milli_to_min(need.get("baseline_milli"))
    if total is None:
        return None
    parts = (
        total,
        milli_to_min(need.get("need_from_sleep_debt_milli")),
        milli_to_min(need.get("need_from_recent_strain_milli")),
        milli_to_min(need.get("need_from_recent_nap_milli")),
    )
    return round(sum(x for x in parts if x), 1)


def sync_sleep(token, start, end, stats):
    sleeps = whoop_collection(token, "/activity/sleep", start, end)
    per_day = {}

    for s in sleeps:
        offset = s.get("timezone_offset", "+00:00")
        # La nuit appartient au jour du REVEIL, pas du coucher.
        day = local_date(s.get("end"), offset)
        if not day:
            continue

        sc = s.get("score") or {}
        state = s.get("score_state")
        scored = state == "SCORED"
        stage = sc.get("stage_summary") or {}
        need = sc.get("sleep_needed") or {}
        is_nap = bool(s.get("nap"))

        deep = milli_to_min(stage.get("total_slow_wave_sleep_time_milli"))
        light = milli_to_min(stage.get("total_light_sleep_time_milli"))
        rem = milli_to_min(stage.get("total_rem_sleep_time_milli"))
        awake = milli_to_min(stage.get("total_awake_time_milli"))
        in_bed = milli_to_min(stage.get("total_in_bed_time_milli"))
        total = round(sum(x for x in (deep, light, rem) if x), 1) if scored else None

        need_total = milli_to_min(need.get("baseline_milli"))
        debt = milli_to_min(need.get("need_from_sleep_debt_milli"))
        strain_need = milli_to_min(need.get("need_from_recent_strain_milli"))
        nap_credit = milli_to_min(need.get("need_from_recent_nap_milli"))
        if need_total is not None:
            need_total = round(sum(x for x in (need_total, debt, strain_need, nap_credit) if x), 1)

        props = {
            "Source Key": txt(f"whoop:sleep:{s['id']}"),
            "Provider": sel("whoop"),
            "Date": {"title": [{"text": {"content": day}}]},
            "Long Date": dat(day),
            "Nap": {"checkbox": is_nap},
            "Score State": sel(state),
            "Source Updated At": dat(s.get("updated_at")),
            "Start": dat(s.get("start")),
            "End": dat(s.get("end")),
            "Timezone Offset": txt(offset),
            "Total Min": num(total),
            "Deep Min": num(deep if scored else None),
            "Light Min": num(light if scored else None),
            "REM Min": num(rem if scored else None),
            "Awake Min": num(awake if scored else None),
            "In Bed Min": num(in_bed if scored else None),
            "Sleep Performance": num(sc.get("sleep_performance_percentage") if scored else None),
            "Sleep Efficiency": num(round(sc["sleep_efficiency_percentage"], 1) if scored and sc.get("sleep_efficiency_percentage") else None),
            "Sleep Consistency": num(sc.get("sleep_consistency_percentage") if scored else None),
            "Respiratory Rate": num(round(sc["respiratory_rate"], 1) if scored and sc.get("respiratory_rate") else None),
            "Sleep Cycles": num(stage.get("sleep_cycle_count") if scored else None),
            "Disturbances": num(stage.get("disturbance_count") if scored else None),
            "Sleep Need Min": num(need_total),
            "Need Baseline Min": num(milli_to_min(need.get("baseline_milli"))),
            "Need From Debt Min": num(debt),
            "Need From Strain Min": num(strain_need),
            "Need From Nap Min": num(nap_credit),
        }

        result = upsert(SLEEP_DB, f"whoop:sleep:{s['id']}", props, s.get("updated_at"))
        stats[f"sleep_{result}"] = stats.get(f"sleep_{result}", 0) + 1

        if scored:
            d = per_day.setdefault(day, {"sleep": 0, "nap": 0, "main": None})
            if is_nap:
                d["nap"] += total or 0
            else:
                d["sleep"] += total or 0
                d["main"] = sc

    # Report des agregats dans le Journal du jour correspondant.
    for day, d in per_day.items():
        page = find_journal_by_date(day)
        if not page:
            continue
        main = d["main"] or {}

        # La sieste, elle, peut s ecrire meme a zero : si ce jour est dans
        # per_day c est qu on a bien recupere au moins un sommeil pour lui,
        # donc l absence de sieste est une information, pas un trou.
        props = {
            "Nap Duration Min": num(round(d["nap"], 1) if d["nap"] else None),
        }

        # Les champs de la nuit principale ne s ecrivent que si on la tient
        # vraiment. Sans cette garde, num(None) efface une valeur juste.
        #
        # LE CAS QUI A REVELE LE BUG (22 octobre 2026)
        # La nuit du 15 octobre a commence le 14 a 23h48. La fenetre
        # glissante de 7 jours partait du 15 a 13h : le sommeil principal
        # etait hors de portee, mais la sieste du 15 apres-midi y etait.
        # Le rollup s executait donc pour ce jour et reecrivait
        # performance, duree, besoin et dette a vide — juste apres qu un
        # backfill les ait correctement remplis. Les donnees n ont jamais
        # manque chez WHOOP : c est nous qui les effacions.
        #
        # Meme regle que le poids et les pas : un champ absent n est pas
        # touche, jamais remis a zero.
        if main:
            props.update({
                "Sleep Duration Min": num(round(d["sleep"], 1) if d["sleep"] else None),
                "Sleep Performance": num(main.get("sleep_performance_percentage")),
                "Sleep Efficiency": num(round(main["sleep_efficiency_percentage"], 1) if main.get("sleep_efficiency_percentage") else None),
                "Sleep Consistency": num(main.get("sleep_consistency_percentage")),
                "Respiratory Rate": num(round(main["respiratory_rate"], 1) if main.get("respiratory_rate") else None),
                "Sleep Debt": num(milli_to_min((main.get("sleep_needed") or {}).get("need_from_sleep_debt_milli"))),
                "Sleep Need Min": num(journal_need(main)),
            })

        notion("PATCH", f"/pages/{page['id']}", json={"properties": props})
        time.sleep(NOTION_PAUSE)
        stats["journal_sleep_rollup"] = stats.get("journal_sleep_rollup", 0) + 1


# =============================================
# Sync : seances -> Activities
# =============================================

def sync_workouts(token, start, end, stats):
    workouts = whoop_collection(token, "/activity/workout", start, end)

    for w in workouts:
        offset = w.get("timezone_offset", "+00:00")
        sc = w.get("score") or {}
        state = w.get("score_state")
        scored = state == "SCORED"
        zones = sc.get("zone_durations") or {}

        sport = (w.get("sport_name") or "unknown").lower()
        activity, subactivity = SPORT_MAP.get(sport, ("Unknown", "Unknown"))

        start_dt = w.get("start")
        end_dt = w.get("end")
        duration = None
        if start_dt and end_dt:
            a = datetime.fromisoformat(start_dt.replace("Z", "+00:00"))
            b = datetime.fromisoformat(end_dt.replace("Z", "+00:00"))
            duration = round((b - a).total_seconds() / 60, 1)

        name = w.get("sport_name") or "Workout"
        props = {
            "Source Key": txt(f"whoop:workout:{w['id']}"),
            "Provider": sel("whoop"),
            "Date": dat(start_dt),
            "End": dat(end_dt),
            "Timezone Offset": txt(offset),
            "Source Updated At": dat(w.get("updated_at")),
            "Activity Type": sel(activity),
            "Subactivity Type": sel(subactivity),
            "Duration (min)": num(duration),
            "Strain": num(round(sc["strain"], 2) if scored and sc.get("strain") is not None else None),
            "Avg HR": num(sc.get("average_heart_rate") if scored else None),
            "Max HR": num(sc.get("max_heart_rate") if scored else None),
            "Calories": num(kj_to_kcal(sc.get("kilojoule")) if scored else None),
            "Distance (km)": num(m_to_km(sc.get("distance_meter")) if scored else None),
            "Altitude Gain": num(round(sc["altitude_gain_meter"]) if scored and sc.get("altitude_gain_meter") else None),
            "Percent Recorded": num(round(sc["percent_recorded"], 1) if scored and sc.get("percent_recorded") else None),
            "Zone 0 (min)": num(milli_to_min(zones.get("zone_zero_milli")) if scored else None),
            "Zone 1 (min)": num(milli_to_min(zones.get("zone_one_milli")) if scored else None),
            "Zone 2 (min)": num(milli_to_min(zones.get("zone_two_milli")) if scored else None),
            "Zone 3 (min)": num(milli_to_min(zones.get("zone_three_milli")) if scored else None),
            "Zone 4 (min)": num(milli_to_min(zones.get("zone_four_milli")) if scored else None),
            "Zone 5 (min)": num(milli_to_min(zones.get("zone_five_milli")) if scored else None),
        }
        result = upsert(ACTIVITIES_DB, f"whoop:workout:{w['id']}", props, w.get("updated_at"),
                        extra_on_create={"Activity Name": {"title": [{"text": {"content": name}}]}})
        stats[f"workout_{result}"] = stats.get(f"workout_{result}", 0) + 1


# =============================================
# Poids (repli -- la source privilegiee est Apple Sante)
# =============================================

def sync_weight(token, stats):
    """
    DESACTIVEE -- conservee pour memoire, plus appelee par main().

    /user/measurement/body ne renvoie que la valeur COURANTE, sans horodatage.
    L ecrire chaque jour fabriquait un faux historique : trente lignes
    identiques donnant l illusion d un poids stable, alors qu elles ne
    reproduisent qu une seule pesee ancienne. Une case vide dit la verite,
    une valeur recopiee ment.

    Le poids viendra du raccourci Apple Sante, qui lit les echantillons avec
    leurs vraies dates. Ne pas rebrancher cette fonction.
    """
    try:
        body = whoop_get(token, "/user/measurement/body")
    except Exception as e:
        stats["weight_error"] = str(e)[:120]
        return
    kg = body.get("weight_kilogram")
    if kg is None:
        return
    today = datetime.now(timezone.utc).date().isoformat()
    page = find_journal_by_date(today)
    if not page:
        return
    if page["properties"].get("Weight", {}).get("number") is not None:
        return  # ne jamais ecraser une valeur deja presente
    notion("PATCH", f"/pages/{page['id']}", json={
        "properties": {"Weight": num(round(kg, 1))}})
    stats["weight_written"] = round(kg, 1)


# =============================================
# Validation du schema
# =============================================

REQUIRED = {
    JOURNAL_DB: {"Source Key": "rich_text", "Date": "date", "Recovery": "number",
                 "Strain": "number", "Score State": "select", "Provider": "select",
                 "Sleep Duration Min": "number", "Steps": "number",
                 "Source Updated At": None},
    SLEEP_DB: {"Source Key": "rich_text", "Total Min": "number", "Nap": "checkbox",
               "Deep Min": "number", "Score State": "select"},
    ACTIVITIES_DB: {"Source Key": "rich_text", "Strain": "number",
                    "Zone 0 (min)": "number", "Provider": "select"},
}


def validate_schema():
    """
    Echoue bruyamment si une propriete manque ou a change de type.

    Le README de ce projet a deja decrit pendant des mois des colonnes qui
    n existaient pas. On verifie plutot que de supposer, et on s arrete net :
    un fallback silencieux produirait des lignes a moitie vides.
    """
    problems = []
    for db_id, needed in REQUIRED.items():
        db = notion("GET", f"/databases/{db_id}")
        schema = db.get("properties", {})
        title = "".join(t["plain_text"] for t in db.get("title", []))
        for name, expected in needed.items():
            if name not in schema:
                problems.append(f"{title}: propriete '{name}' absente")
            elif expected and schema[name]["type"] != expected:
                problems.append(
                    f"{title}: '{name}' est de type {schema[name]['type']}, attendu {expected}")
    return problems


# =============================================
# Reconciliation
# =============================================

def reconcile(token, days, verbose=True):
    """
    Compare ce que WHOOP a et ce que Notion a. N ecrit rien.

    C est le filet qui manquait : un script peut se terminer en succes tout
    en n ayant rien ecrit. Ici on compte des deux cotes et on compare.
    """
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    s, e = start.isoformat().replace("+00:00", "Z"), end.isoformat().replace("+00:00", "Z")

    report = {}
    for label, path, db_id, prefix in [
        ("cycles", "/cycle", JOURNAL_DB, "whoop:cycle:"),
        ("sleeps", "/activity/sleep", SLEEP_DB, "whoop:sleep:"),
        ("workouts", "/activity/workout", ACTIVITIES_DB, "whoop:workout:"),
    ]:
        records = whoop_collection(token, path, s, e)
        missing = []
        for rec in records:
            if not find_by_source_key(db_id, f"{prefix}{rec['id']}"):
                missing.append(str(rec["id"]))
        report[label] = {"whoop": len(records), "manquants": missing}
        if verbose:
            mark = "OK " if not missing else "!! "
            print(f"{mark}{label:10} WHOOP={len(records):4}  manquants dans Notion={len(missing)}")
            for m in missing[:5]:
                print(f"     - {m}")
    return report


# =============================================
# Doctor
# =============================================

def doctor():
    print("=== WHOOP -> Notion : diagnostic ===\n")
    ok = True

    print("Variables d environnement")
    for name in ["WHOOP_CLIENT_ID", "WHOOP_CLIENT_SECRET", "NOTION_TOKEN", "WHOOP_AUTH_DB",
                 "NOTION_JOURNAL_DB", "NOTION_SLEEP_DB", "NOTION_ACTIVITIES_DB"]:
        present = bool(os.environ.get(name))
        print(f"  {'OK ' if present else 'MANQUANT '} {name}")
        ok &= present

    print("\nOAuth WHOOP")
    try:
        token = whoop_auth.get_access_token()
        print("  OK  refresh token consomme et rotation enregistree")
    except Exception as e:
        print(f"  ECHEC  {e}")
        return False

    print("\nAPI WHOOP")
    try:
        p = whoop_get(token, "/user/profile/basic")
        print(f"  OK  {p.get('first_name')} {p.get('last_name')}")
    except Exception as e:
        print(f"  ECHEC  {e}")
        ok = False

    print("\nAPI Notion")
    try:
        notion("GET", f"/databases/{JOURNAL_DB}")
        print("  OK  Journal accessible")
    except Exception as e:
        print(f"  ECHEC  {e}")
        return False

    print("\nSchema Notion")
    problems = validate_schema()
    if problems:
        ok = False
        for p in problems:
            print(f"  ECHEC  {p}")
    else:
        print("  OK  les trois bases ont les proprietes attendues")

    print("\nFraicheur des donnees")
    try:
        r = reconcile(token, 7, verbose=False)
        for label, d in r.items():
            mark = "OK " if not d["manquants"] else "!! "
            print(f"  {mark}{label}: {d['whoop']} chez WHOOP, {len(d['manquants'])} absents de Notion")
            ok &= not d["manquants"]
    except Exception as e:
        print(f"  ECHEC  {e}")
        ok = False

    print("\n=>", "tout va bien" if ok else "au moins un probleme ci-dessus")
    return ok


# =============================================
# Main
# =============================================

# Pas de ping vers Healthchecks ici : c est le workflow GitHub qui l envoie,
# apres que WHOOP ET YAZIO aient tourne. Quand ce script pingait lui-meme, il
# annoncait "tout va bien" avant meme le demarrage de YAZIO : un runner tue
# entre les deux laissait le check au vert alors qu une sync n avait pas
# tourne. C est precisement la panne silencieuse que le monitoring existe
# pour attraper. Le script se contente de sortir en erreur ; le workflow
# traduit ca en /fail.


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7, help="fenetre glissante (defaut 7)")
    ap.add_argument("--backfill", type=int, help="rattrapage sur N jours")
    ap.add_argument("--reconcile", type=int, help="comparer WHOOP et Notion sur N jours")
    ap.add_argument("--doctor", action="store_true", help="diagnostic, n ecrit rien")
    args = ap.parse_args()

    if not NOTION_TOKEN:
        sys.exit("NOTION_TOKEN manquant.")

    if args.doctor:
        sys.exit(0 if doctor() else 1)

    token = whoop_auth.get_access_token()

    if args.reconcile:
        reconcile(token, args.reconcile)
        return

    problems = validate_schema()
    if problems:
        sys.exit("Schema Notion invalide :\n  " + "\n  ".join(problems))

    days = args.backfill or args.days
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    s = start.isoformat().replace("+00:00", "Z")
    e = end.isoformat().replace("+00:00", "Z")

    print(f"Fenetre : {start.date()} -> {end.date()} ({days} jours)")
    stats = {"journal_created": 0, "journal_updated": 0, "journal_skipped": 0}

    try:
        sync_cycles(token, s, e, stats)
        sync_sleep(token, s, e, stats)
        sync_workouts(token, s, e, stats)
    except Exception:
        raise

    for k in sorted(stats):
        print(f"  {k}: {stats[k]}")

    print("Termine.")


if __name__ == "__main__":
    main()

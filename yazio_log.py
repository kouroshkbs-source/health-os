"""
Notion -> YAZIO : enregistre dans YAZIO les repas deposes dans la base
Notion « Repas a logger ».

POURQUOI CE FICHIER EXISTE (12 novembre 2026)
Logger un repas dans l app YAZIO demande de chercher chaque aliment et de
taper les grammes. Resultat : les repas etaient saisis tard ou pas du tout,
et le Journal restait faux. Ici, on depose une ligne par aliment dans Notion
(a la main ou via Claude : « midi, 300 g de riz, 150 g de poulet ») et ce
script l ecrit dans YAZIO. yazio_sync.py, qui tourne juste apres, rapatrie
le tout dans le Journal comme n importe quel repas saisi dans l app.
YAZIO reste la source de verite.

L API EST NON OFFICIELLE
Meme serveur et meme version que yazio_sync.py (yzapi.yazio.com/v15). La
requete d ecriture vient du client open source `yazio` (npm, v1.1.3) :
  POST /user/consumed-items
  {"recipe_portions": [], "simple_products": [],
   "products": [{"id", "product_id", "date", "daytime", "amount",
                 "serving": null, "serving_quantity": null}]}
`id` est un UUID choisi par le client. YAZIO peut changer ca sans prevenir :
si tout part en « Erreur », c est la premiere chose a verifier.
Les dates partent au format "AAAA-MM-JJ HH:MM:SS", celui que l API renvoie
elle-meme (yazio_sync.py fait un replace(" ", "T") dessus).

TROIS FACONS DE REMPLIR UNE LIGNE
1. Aliment connu : `YAZIO Product ID` + `Grammes`. Statut « A logger ».
2. Ajout rapide : pas de Product ID, mais `Calories` (et si possible
   `Proteines`, `Glucides`, `Lipides`) pour la portion mangee. Statut
   « A logger ». Part dans YAZIO comme un « simple product » : compte dans
   les totaux du jour et du Journal, mais n apparait pas dans Calculator ni
   dans Food, puisque ce n est pas un produit du catalogue.
3. Recherche : juste un nom, Statut « A chercher ». Le script interroge le
   catalogue YAZIO et ecrit jusqu a 5 candidats dans `Resultat` (Statut
   « Candidats »). Rien n est logge : on choisit le bon, on copie son id
   dans `YAZIO Product ID`, on met les grammes et on repasse « A logger ».
   On ne prend pas le premier resultat d office : un mauvais aliment logge
   en silence fausserait les chiffres sans que personne le voie.

PAS DE DOUBLON, MEME SI ON REJOUE
L id envoye a YAZIO est derive de l id de la ligne Notion (uuid5). Avant
d ecrire, on regarde si YAZIO a deja cet id pour ce jour. Si le script
plante entre l ecriture YAZIO et la mise a jour Notion, le run suivant
retrouve l aliment et marque simplement la ligne « Logge ».

UNE LIGNE EN ERREUR N ARRETE RIEN
Chaque ligne est traitee seule ; un echec est ecrit dans sa colonne
« Resultat » et le script sort toujours en succes, pour ne jamais bloquer
le sync qui suit.

Usage :
  python yazio_log.py
"""

import sys
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

import yazio_sync as ys

INBOX_DB = ys._require_env("NOTION_INBOX_DB")
TZ = ZoneInfo("Europe/Brussels")
DAYTIMES = {"breakfast", "lunch", "dinner", "snack"}
# Heure posee sur l aliment dans YAZIO, selon le repas.
MEAL_TIME = {"breakfast": "08:00:00", "lunch": "13:00:00", "dinner": "20:00:00", "snack": "16:00:00"}
# Espace de noms fixe : le meme id Notion donne toujours le meme id YAZIO.
NAMESPACE = uuid.UUID("6f1d2c1e-7a54-4c6b-9d0e-2b8a5f3c9e41")


def _text(prop):
    return "".join(t.get("plain_text", "") for t in (prop or {}).get("rich_text", [])).strip()


def _title(prop):
    return "".join(t.get("plain_text", "") for t in (prop or {}).get("title", [])).strip()


def parse_row(page):
    """Renvoie (item, erreur). item est pret pour YAZIO, ou None."""
    p = page["properties"]
    name = _title(p.get("Aliment")) or "(sans nom)"
    product_id = _text(p.get("YAZIO Product ID"))
    grams = (p.get("Grammes") or {}).get("number")
    daytime = ((p.get("Repas") or {}).get("select") or {}).get("name")
    date = ((p.get("Date") or {}).get("date") or {}).get("start")

    kcal = (p.get("Calories") or {}).get("number")
    if daytime not in DAYTIMES:
        return None, f"Repas invalide : {daytime}"
    # Sans date, c est aujourd hui a Bruxelles (le runner GitHub est en UTC).
    day = (date or datetime.now(TZ).date().isoformat())[:10]
    item = {
        "name": name,
        "id": str(uuid.uuid5(NAMESPACE, page["id"])),
        "date": day,
        "daytime": daytime,
    }

    if product_id:
        try:
            uuid.UUID(product_id)
        except (ValueError, AttributeError, TypeError):
            return None, f"YAZIO Product ID invalide : '{product_id}'"
        if not grams or grams <= 0:
            return None, f"Grammes invalide : {grams}"
        item.update(kind="product", product_id=product_id, amount=grams)
        return item, None

    # Pas de produit : ajout rapide, il faut au moins les calories.
    if kcal is None or kcal < 0:
        return None, "Ni YAZIO Product ID ni Calories : rien a logger"
    macro = lambda col: (p.get(col) or {}).get("number") or 0
    item.update(kind="simple", nutrients={
        "energy.energy": kcal,
        "nutrient.protein": macro("Protéines"),
        "nutrient.carb": macro("Glucides"),
        "nutrient.fat": macro("Lipides"),
    })
    return item, None


def mark(page_id, status, result, item_id=None):
    props = {
        "Statut": {"select": {"name": status}},
        "Résultat": {"rich_text": [{"text": {"content": result[:1900]}}]},
    }
    if item_id:
        props["YAZIO Item ID"] = {"rich_text": [{"text": {"content": item_id}}]}
    ys.notion_update_page(page_id, props)


def already_in_yazio(token, item, cache):
    """True si YAZIO a deja cet id pour ce jour (rejeu apres un plantage)."""
    day = item["date"]
    if day not in cache:
        consumed = ys.yazio_get_consumed(token, day)
        cache[day] = {x.get("id")
                      for key in ("products", "simple_products")
                      for x in consumed.get(key, [])}
    return item["id"] in cache[day]


def yazio_add(token, item):
    when = f"{item['date']} {MEAL_TIME[item['daytime']]}"
    body = {"recipe_portions": [], "simple_products": [], "products": []}
    if item["kind"] == "product":
        body["products"].append({
            "id": item["id"],
            "product_id": item["product_id"],
            "date": when,
            "daytime": item["daytime"],
            "amount": item["amount"],
            "serving": None,
            "serving_quantity": None,
        })
    else:
        body["simple_products"].append({
            "id": item["id"],
            "date": when,
            "daytime": item["daytime"],
            "name": item["name"],
            "nutrients": item["nutrients"],
        })
    return requests.post(
        f"{ys.YAZIO_BASE}/user/consumed-items",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json=body,
        timeout=30,
    )


def yazio_search(token, query):
    """Jusqu a 5 candidats du catalogue YAZIO pour un nom d aliment."""
    headers = {"Authorization": f"Bearer {token}"}
    url = f"{ys.YAZIO_BASE}/products/search"
    r = requests.get(url, headers=headers, timeout=30, params={
        "query": query, "sex": "male",
        "countries": "BE,FR,NL,DE", "locales": "fr_BE,fr_FR,nl_BE,en_US",
    })
    if not r.ok:
        # Pays ou langues refuses : on retente avec le nom seul.
        r = requests.get(url, headers=headers, timeout=30, params={"query": query})
    r.raise_for_status()
    return r.json()[:5]


def search_rows(token, rows, now):
    for page in rows:
        name = _title(page["properties"].get("Aliment"))
        if not name:
            mark(page["id"], "Erreur", "Rien a chercher : la colonne Aliment est vide")
            continue
        try:
            hits = yazio_search(token, name)
            if not hits:
                mark(page["id"], "Erreur", f"Aucun resultat YAZIO pour « {name} »")
                continue
            lines = []
            for i, h in enumerate(hits, 1):
                kcal = (h.get("nutrients") or {}).get("energy.energy")
                per100 = f"{kcal * 100:.0f} kcal/100 {h.get('base_unit', 'g')}" if kcal is not None else "kcal ?"
                producer = h.get("producer") or "sans marque"
                lines.append(f"{i}) {h.get('name')} — {producer} — {per100} — {h.get('product_id')}")
            print(f"  CHERCHE  {name} -> {len(hits)} candidat(s)")
            mark(page["id"], "Candidats", f"Recherche du {now}\n" + "\n".join(lines))
        except Exception as e:
            print(f"  ERREUR   recherche {name} -> {e}")
            try:
                mark(page["id"], "Erreur", f"Recherche impossible : {e}")
            except Exception:
                pass


def main():
    print("Notion -> YAZIO : repas a logger")
    todo = ys.notion_query(INBOX_DB, {"or": [
        {"property": "Statut", "select": {"equals": "À logger"}},
        {"property": "Statut", "select": {"equals": "À chercher"}},
    ]})
    if not todo:
        # Cas normal 47 fois sur 48 : on ne se connecte meme pas a YAZIO.
        print("  Rien a logger.")
        return

    status_of = lambda pg: ((pg["properties"].get("Statut") or {}).get("select") or {}).get("name")
    rows = [pg for pg in todo if status_of(pg) == "À logger"]
    to_search = [pg for pg in todo if status_of(pg) == "À chercher"]
    print(f"  {len(rows)} a logger, {len(to_search)} a chercher")
    token = ys.yazio_login()
    cache = {}
    now = datetime.now(TZ).strftime("%d/%m %H:%M")
    search_rows(token, to_search, now)

    for page in rows:
        item, err = parse_row(page)
        if err:
            print(f"  ERREUR ligne {page['id'][:8]} : {err}")
            mark(page["id"], "Erreur", err)
            continue
        qty = f"{item['amount']:g} g" if item["kind"] == "product" else f"{item['nutrients']['energy.energy']:g} kcal, ajout rapide"
        label = f"{item['name']} {qty} ({item['daytime']}, {item['date']})"
        try:
            if already_in_yazio(token, item, cache):
                print(f"  DEJA LA  {label}")
                mark(page["id"], "Loggé", f"Deja present dans YAZIO, verifie le {now}", item["id"])
                continue
            r = yazio_add(token, item)
            if r.ok:
                print(f"  OK       {label}")
                mark(page["id"], "Loggé", f"Logge dans YAZIO le {now}", item["id"])
                cache.setdefault(item["date"], set()).add(item["id"])
            else:
                print(f"  ERREUR   {label} -> {r.status_code}")
                mark(page["id"], "Erreur", f"YAZIO a repondu {r.status_code} : {r.text[:300]}")
        except Exception as e:  # une ligne ne doit jamais arreter les autres
            print(f"  ERREUR   {label} -> {e}")
            try:
                mark(page["id"], "Erreur", f"Exception : {e}")
            except Exception:
                pass


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # Jamais d echec : le sync YAZIO -> Notion doit tourner apres nous.
        print(f"  yazio_log a plante sans rien bloquer : {e}")
    sys.exit(0)

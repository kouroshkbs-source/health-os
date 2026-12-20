"""
WHOOP OAuth2 -- autorisation one-shot + refresh automatique.

POURQUOI CE FICHIER EXISTE
--------------------------
Le refresh token WHOOP est ROTATIF : chaque appel de refresh invalide
l'ancien token et en renvoie un nouveau. Impossible donc de le poser dans
un GitHub Secret figé -- il faut un stockage en lecture/ecriture partage
entre le PC local et GitHub Actions.

Solution retenue : une petite DB Notion ("WHOOP Auth"). Zero infra en plus,
reutilise le NOTION_TOKEN deja present partout.

Usage:
  python whoop_auth.py --init-store [PARENT_PAGE_ID]  # cree la DB de stockage
  python whoop_auth.py --setup                        # autorisation initiale
  python whoop_auth.py --test                         # verifie le refresh
"""

import os
import sys
import urllib.parse
from datetime import datetime, timedelta, timezone

import requests

# =============================================
# Config
# =============================================

WHOOP_AUTH_URL = "https://api.prod.whoop.com/oauth/oauth2/auth"
WHOOP_TOKEN_URL = "https://api.prod.whoop.com/oauth/oauth2/token"
WHOOP_API = "https://api.prod.whoop.com/developer/v2"

REDIRECT_URI = os.environ.get("WHOOP_REDIRECT_URI", "http://localhost:8080/callback")
CLIENT_ID = os.environ.get("WHOOP_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("WHOOP_CLIENT_SECRET", "")

SCOPES = [
    "read:recovery",
    "read:sleep",
    "read:workout",
    "read:cycles",
    "read:body_measurement",
    "read:profile",
    "offline",
]

NOTION_TOKEN = os.environ.get("NOTION_TOKEN", "")
NOTION_API = "https://api.notion.com/v1"
NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Notion-Version": "2022-06-28",
    "Content-Type": "application/json",
}

# Rempli par --init-store, puis colle ici (ou passe en variable d'env).
WHOOP_AUTH_DB = os.environ.get("WHOOP_AUTH_DB", "")

# Page fixe de la DB "Today" -- parent par defaut de la DB de stockage.
DEFAULT_PARENT_PAGE = os.environ.get("NOTION_PARENT_PAGE", "")  # page Notion qui accueille la base WHOOP Auth

STORE_KEY = "refresh_token"
ACCESS_KEY = "access_token"

# Marge avant expiration : on ne reutilise un access token que s il lui reste
# au moins ce delai, pour ne pas le voir expirer en plein milieu d un run.
ACCESS_MARGIN_SECONDS = 300


# =============================================
# Notion -- helpers
# =============================================

def _notion(method, path, **kwargs):
    r = requests.request(method, f"{NOTION_API}{path}", headers=NOTION_HEADERS, **kwargs)
    if not r.ok:
        raise RuntimeError(f"Notion {method} {path} -> {r.status_code}: {r.text[:400]}")
    return r.json()


def init_store(parent_page_id=DEFAULT_PARENT_PAGE):
    """Cree la DB Notion qui stocke les tokens. A lancer une seule fois."""
    db = _notion("POST", "/databases", json={
        "parent": {"type": "page_id", "page_id": parent_page_id},
        "title": [{"type": "text", "text": {"content": "WHOOP Auth"}}],
        "properties": {
            "Key": {"title": {}},
            "Value": {"rich_text": {}},
            "Previous": {"rich_text": {}},
            "Updated": {"date": {}},
        },
    })
    print(f"DB creee. Ajoute ceci a ton environnement :\n\n  WHOOP_AUTH_DB={db['id']}\n")
    return db["id"]


def _store_row(key=STORE_KEY):
    """Retourne la page Notion qui porte le refresh token, ou None."""
    if not WHOOP_AUTH_DB:
        raise RuntimeError("WHOOP_AUTH_DB non defini. Lance d'abord --init-store.")
    res = _notion("POST", f"/databases/{WHOOP_AUTH_DB}/query", json={
        "filter": {"property": "Key", "title": {"equals": key}},
        "page_size": 1,
    })
    return res["results"][0] if res["results"] else None


def load_access_token():
    """
    Renvoie l access token encore valide s il y en a un, sinon None.

    Chaque refresh consomme le refresh token et en emet un nouveau. Moins on
    tourne, moins on a d occasions de casser la chaine. Un access token vit
    une heure : inutile d en redemander un a chaque passage du cron.
    """
    try:
        row = _store_row(ACCESS_KEY)
    except RuntimeError:
        return None
    if not row:
        return None
    token = "".join(t["plain_text"] for t in row["properties"]["Value"]["rich_text"])
    expiry = row["properties"].get("Updated", {}).get("date")
    if not token or not expiry:
        return None
    exp = datetime.fromisoformat(expiry["start"].replace("Z", "+00:00"))
    if exp - datetime.now(timezone.utc) < timedelta(seconds=ACCESS_MARGIN_SECONDS):
        return None
    return token


def save_access_token(token, expires_in):
    expiry = datetime.now(timezone.utc) + timedelta(seconds=int(expires_in or 3600))
    props = {
        "Key": {"title": [{"text": {"content": ACCESS_KEY}}]},
        "Value": {"rich_text": [{"text": {"content": token}}]},
        "Updated": {"date": {"start": expiry.isoformat()}},
    }
    row = _store_row(ACCESS_KEY)
    if row:
        _notion("PATCH", f"/pages/{row['id']}", json={"properties": props})
    else:
        _notion("POST", "/pages",
                json={"parent": {"database_id": WHOOP_AUTH_DB}, "properties": props})


def load_refresh_token():
    row = _store_row()
    if not row:
        raise RuntimeError("Aucun refresh token stocke. Lance d'abord --setup.")
    rt = "".join(t["plain_text"] for t in row["properties"]["Value"]["rich_text"])
    if not rt:
        raise RuntimeError("Refresh token vide dans Notion. Relance --setup.")
    return rt


def save_refresh_token(new_token):
    """
    Ecrit le nouveau refresh token et archive le precedent.

    Appele AVANT toute autre requete : si le script plante juste apres un
    refresh reussi sans avoir sauvegarde, la chaine est cassee et il faut
    tout reautoriser a la main. On sauvegarde donc en premier, toujours.
    """
    now = datetime.now(timezone.utc).isoformat()
    row = _store_row()
    previous = ""
    if row:
        previous = "".join(t["plain_text"] for t in row["properties"]["Value"]["rich_text"])

    props = {
        "Key": {"title": [{"text": {"content": STORE_KEY}}]},
        "Value": {"rich_text": [{"text": {"content": new_token}}]},
        "Previous": {"rich_text": [{"text": {"content": previous}}]},
        "Updated": {"date": {"start": now}},
    }

    if row:
        _notion("PATCH", f"/pages/{row['id']}", json={"properties": props})
    else:
        _notion("POST", "/pages", json={"parent": {"database_id": WHOOP_AUTH_DB}, "properties": props})


# =============================================
# WHOOP OAuth
# =============================================

def _check_credentials():
    if not CLIENT_ID or not CLIENT_SECRET:
        sys.exit("WHOOP_CLIENT_ID / WHOOP_CLIENT_SECRET manquants dans l'environnement.")
    if not NOTION_TOKEN:
        sys.exit("NOTION_TOKEN manquant dans l'environnement.")


STATE = "healthos"


def consent_url():
    params = {
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "state": STATE,
    }
    return f"{WHOOP_AUTH_URL}?{urllib.parse.urlencode(params)}"


def exchange(code):
    """Echange le code d'autorisation contre les tokens, et stocke le refresh."""
    _check_credentials()
    r = requests.post(WHOOP_TOKEN_URL, data={
        "grant_type": "authorization_code",
        "code": code,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "redirect_uri": REDIRECT_URI,
    })
    if not r.ok:
        sys.exit(f"Echange du code echoue -> {r.status_code}: {r.text[:400]}")
    data = r.json()
    if "refresh_token" not in data:
        sys.exit("Pas de refresh token renvoye. Le scope 'offline' est-il demande ?")
    save_refresh_token(data["refresh_token"])
    save_access_token(data["access_token"], data.get("expires_in"))
    print(f"OK. Refresh token stocke. Access token valide {data.get('expires_in')}s.")
    return data["access_token"]


def get_access_token():
    """
    Point d'entree pour whoop_sync.py.
    Lit le refresh token dans Notion, le consomme, sauvegarde le nouveau.
    """
    _check_credentials()

    cached = load_access_token()
    if cached:
        return cached

    refresh_token = load_refresh_token()

    r = requests.post(WHOOP_TOKEN_URL, data={
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "scope": "offline",
    })
    if not r.ok:
        raise RuntimeError(
            f"Refresh echoue -> {r.status_code}: {r.text[:400]}\n"
            "Si c'est un 400/401, la chaine de rotation est cassee : relance --setup."
        )

    data = r.json()
    # Sauvegarde AVANT de rendre la main : voir docstring de save_refresh_token.
    if "refresh_token" in data:
        save_refresh_token(data["refresh_token"])
    if "access_token" in data:
        save_access_token(data["access_token"], data.get("expires_in"))
    return data["access_token"]


# =============================================
# CLI
# =============================================

def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return
    cmd = args[0]
    if cmd == "--init-store":
        init_store(args[1] if len(args) > 1 else DEFAULT_PARENT_PAGE)
    elif cmd == "--url":
        _check_credentials()
        print(consent_url())
    elif cmd == "--exchange":
        if len(args) < 2:
            sys.exit("Usage: python whoop_auth.py --exchange <CODE>")
        exchange(args[1])
    elif cmd == "--test":
        token = get_access_token()
        p = requests.get(f"{WHOOP_API}/user/profile/basic",
                         headers={"Authorization": f"Bearer {token}"}).json()
        print(f"Connecte : {p.get('first_name')} {p.get('last_name')} ({p.get('email')})")
        b = requests.get(f"{WHOOP_API}/user/measurement/body",
                         headers={"Authorization": f"Bearer {token}"})
        if b.ok:
            d = b.json()
            print(f"Poids remonte par WHOOP : {d.get('weight_kilogram')} kg "
                  f"| taille {d.get('height_meter')} m | FC max {d.get('max_heart_rate')}")
        else:
            print(f"Body measurement -> {b.status_code}: {b.text[:200]}")
    else:
        print(__doc__)


if __name__ == "__main__":
    main()

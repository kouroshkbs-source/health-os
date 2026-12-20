// =====================================================================
// Socle commun des fonctions Netlify du Health OS.
//
// Trois responsabilites, et rien d autre :
//   1. lire les variables d environnement Netlify
//   2. verifier le jeton du dashboard
//   3. renvoyer du JSON avec des en-tetes qui ne fuient pas
//
// Le jeton passe UNIQUEMENT par l en-tete Authorization, jamais par la
// query string. Raison : une query string finit dans les logs Netlify,
// dans l en-tete Referer des requetes sortantes, et dans le cache de
// n importe quel CDN intermediaire. Le fragment d URL (#k=...) n est,
// lui, jamais envoye au serveur : c est la que les widgets vont chercher
// le jeton, et ils le repassent en en-tete au moment du fetch.
// =====================================================================

export const NOTION_VERSION = "2022-06-28";
export const TZ = "Europe/Brussels";

export function env(name) {
  if (typeof Netlify !== "undefined" && Netlify.env) {
    const v = Netlify.env.get(name);
    if (v) return v;
  }
  return process.env[name];
}

// Les identifiants des bases Notion viennent des variables Netlify.
export const JOURNAL_DB = env("NOTION_JOURNAL_DB");
export const SLEEP_DB = env("NOTION_SLEEP_DB");

const HEADERS = {
  "Content-Type": "application/json; charset=utf-8",
  // no-store : ces reponses ne doivent etre mises en cache nulle part,
  // ni par le navigateur ni par le CDN Netlify. Un cache partage indexe
  // sur l URL seule servirait les donnees a un anonyme.
  "Cache-Control": "no-store, private, max-age=0",
  "Referrer-Policy": "no-referrer",
  "X-Content-Type-Options": "nosniff",
  "X-Robots-Tag": "noindex, nofollow",
};

export function json(body, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: HEADERS });
}

// Comparaison a temps constant : evite qu un attaquant devine le jeton
// caractere par caractere en mesurant le temps de reponse.
function safeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return false;
  if (a.length === 0 || a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

// Renvoie une Response si la requete doit etre refusee, null si elle passe.
export function denied(req) {
  const expected = env("DASHBOARD_TOKEN");
  if (!expected) return json({ error: "DASHBOARD_TOKEN absent cote Netlify" }, 500);
  const header = req.headers.get("authorization") || "";
  const supplied = header.startsWith("Bearer ") ? header.slice(7).trim() : "";
  if (!safeEqual(supplied, expected)) return json({ error: "unauthorized" }, 401);
  return null;
}

// Borne le parametre days. Sans borne, un seul appel peut declencher des
// centaines de requetes Notion et faire tomber le rate limit.
export function clampDays(raw, fallback, max = 90) {
  const n = parseInt(raw ?? "", 10);
  if (!Number.isFinite(n)) return fallback;
  return Math.min(Math.max(n, 1), max);
}

export function today() {
  return new Date().toLocaleDateString("sv-SE", { timeZone: TZ });
}

export function shiftDate(iso, days) {
  const d = new Date(iso + "T12:00:00Z");
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
}

export async function notionQuery(dbId, body) {
  const token = env("NOTION_TOKEN");
  if (!token) throw new Error("NOTION_TOKEN absent cote Netlify");
  const res = await fetch(`https://api.notion.com/v1/databases/${dbId}/query`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      "Notion-Version": NOTION_VERSION,
      "Content-Type": "application/json",
    },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(`Notion ${res.status}: ${text.slice(0, 200)}`);
  }
  return res.json();
}

// --- Lecteurs de proprietes -----------------------------------------
// Principe repris du sync : une valeur absente vaut null, jamais zero.
// Zero est une vraie mesure ; l afficher a la place d une absence
// fabrique de la donnee fausse.

export function num(prop) {
  if (!prop || prop.number === null || prop.number === undefined) return null;
  return prop.number;
}

export function txt(prop) {
  if (!prop) return null;
  if (prop.rich_text) return prop.rich_text.map((t) => t.plain_text).join("") || null;
  if (prop.title) return prop.title.map((t) => t.plain_text).join("") || null;
  return null;
}

export function sel(prop) {
  return prop?.select?.name ?? null;
}

export function bool(prop) {
  return prop?.checkbox === true;
}

export function dat(prop) {
  return prop?.date?.start ?? null;
}

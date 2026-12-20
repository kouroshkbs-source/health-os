// =====================================================================
// /api/wake-sync — le reveil du sync WHOOP.
//
// POURQUOI CETTE FONCTION EXISTE
//
// Le scheduler de GitHub Actions execute les workflows programmes en
// priorite basse : la documentation dit qu ils peuvent etre retardes en
// charge, et purement sautes. Mesure faite sur ce depot les 20 et 21
// septembre 2026 : cinq executions en seize heures au lieu de trente-
// deux, avec des trous de 2h23, 2h40, puis 5h14. Tous les runs etaient
// VERTS — le job ne plantait pas, il n etait simplement pas lance.
//
// Cette fonction ne fait qu une chose : sonner a la porte de GitHub
// toutes les trente minutes. Elle ne touche jamais au token WHOOP.
// Le script Python, la rotation du refresh token et le garde-fou
// concurrency restent exactement ou ils sont.
//
// Le cron GitHub reste en place et n est PAS supprime : quand Netlify
// tombe, il finit par passer. Deux reveils independants valent mieux
// qu un. Le concurrency du workflow empeche deux syncs simultanees,
// c est ce qui rend ce doublon sans danger pour le token rotatif.
//
// CE QU IL FAUT SAVOIR POUR LA DEBOGUER
//
// - GH_DISPATCH_TOKEN est une variable d environnement Netlify. C est
//   un PAT GitHub fine-grained, limite au seul depot du sync,
//   avec la seule permission Actions: write. Rien d autre.
// - Netlify fige les variables d environnement AU MOMENT DU DEPLOIEMENT.
//   Ajouter ou changer la variable ne suffit pas : il faut redeployer.
// - Une fonction programmee ne repond pas aux requetes HTTP en
//   production. Pour verifier qu elle tourne : les logs de fonction
//   cote Netlify, ou l onglet Actions de GitHub, ou un run declenche
//   par l API apparait comme lance manuellement.
// - Si le PAT expire, cette fonction echoue en silence cote Netlify.
//   Le filet : le cron GitHub finit par passer, avec du retard, et
//   Healthchecks signale ce retard.
// =====================================================================

// "proprietaire/depot" du depot qui porte sync.yml (variable Netlify).
const [OWNER, REPO] = (process.env.SYNC_REPOSITORY || "").split("/");
const WORKFLOW = "sync.yml";

export default async () => {
  const token = process.env.GH_DISPATCH_TOKEN;

  if (!token) {
    console.error(
      "[wake-sync] GH_DISPATCH_TOKEN absent. " +
      "Soit la variable n existe pas cote Netlify, soit le site n a pas " +
      "ete redeploye depuis son ajout."
    );
    return new Response("token absent", { status: 500 });
  }

  if (!OWNER || !REPO) {
    console.error("[wake-sync] SYNC_REPOSITORY absent (format proprietaire/depot).");
    return new Response("depot absent", { status: 500 });
  }

  const url =
    `https://api.github.com/repos/${OWNER}/${REPO}` +
    `/actions/workflows/${WORKFLOW}/dispatches`;

  let res;
  try {
    res = await fetch(url, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
        "User-Agent": "health-os-wake-sync",
      },
      // mode est declare required dans sync.yml : on l envoie explicitement
      // plutot que de compter sur la valeur par defaut.
      body: JSON.stringify({ ref: "main", inputs: { mode: "sync" } }),
    });
  } catch (e) {
    console.error("[wake-sync] GitHub injoignable :", e && e.message);
    return new Response("github injoignable", { status: 502 });
  }

  // GitHub repond 204 sans corps quand le declenchement est accepte.
  if (res.status === 204) {
    console.log("[wake-sync] workflow declenche");
    return new Response("ok", { status: 200 });
  }

  // 401 : le PAT est invalide ou expire.
  // 403 : le PAT n a pas la permission Actions: write sur ce depot.
  // 404 : depot ou fichier de workflow introuvable — verifier les trois
  //       constantes en haut de ce fichier.
  // 422 : une entree requise du workflow_dispatch manque.
  const body = await res.text().catch(() => "");
  console.error(
    `[wake-sync] GitHub a refuse : HTTP ${res.status} ${body.slice(0, 300)}`
  );
  return new Response("echec", { status: 502 });
};

// Decale de :17 et :47 du cron GitHub, pour que les deux reveils ne
// tombent jamais ensemble : en pratique une tentative tous les quarts
// d heure. Netlify lit ce cron en UTC, ce qui est sans effet sur un
// intervalle de trente minutes.
export const config = { schedule: "2,32 * * * *" };

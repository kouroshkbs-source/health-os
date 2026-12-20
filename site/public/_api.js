/* =====================================================================
   Acces aux endpoints du Health OS depuis un widget embarque.

   Le jeton vit dans le FRAGMENT de l URL du widget :
     https://<ton-site>.netlify.app/index.html#k=<jeton>
   Un fragment n est jamais transmis au serveur : il n apparait ni dans
   les logs Netlify, ni dans l en-tete Referer, ni dans un cache CDN.
   Le widget le relit cote navigateur et le repasse en en-tete
   Authorization au moment du fetch.

   Repli : si Notion devait avaler le fragment, ?k=<jeton> fonctionne
   aussi. Dans ce cas le jeton apparait dans le log de la page (pas dans
   celui de l API), et il est efface de la barre d adresse aussitot lu.
   ===================================================================== */
(function () {
  var token = "";
  var m = (location.hash || "").match(/[#&]k=([^&]+)/);
  if (m) {
    token = decodeURIComponent(m[1]);
  } else {
    var q = new URLSearchParams(location.search).get("k");
    if (q) {
      token = q;
      try {
        var clean = location.pathname + "#k=" + encodeURIComponent(q);
        history.replaceState(null, "", clean);
      } catch (e) {}
    }
  }

  window.HEALTH_TOKEN = token;

  window.healthFetch = async function (path) {
    if (!token) throw new Error("JETON MANQUANT DANS L URL");
    var res = await fetch(path, {
      headers: { Authorization: "Bearer " + token },
      cache: "no-store",
    });
    if (res.status === 401) throw new Error("JETON INVALIDE");
    if (!res.ok) throw new Error("HTTP " + res.status);
    var json = await res.json();
    if (json && json.error) throw new Error(json.error);
    return json;
  };
})();

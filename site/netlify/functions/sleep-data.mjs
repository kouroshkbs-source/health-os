// =====================================================================
// /api/sleep-data — les N dernieres nuits.
//
// Source : la base Sleep Data, filtree sur Long Date (vraie propriete
// date) et sur Nap = false. Les siestes sont des lignes a part et ne
// doivent jamais etre melangees aux nuits.
//
// Tout sort en MINUTES. La conversion en heures est du travail
// d affichage, pas du travail d API : une seule unite circule.
// =====================================================================

import { denied, json, notionQuery, num, txt, sel, dat, bool, SLEEP_DB, clampDays, today, shiftDate } from "./_shared.mjs";

export default async (req) => {
  const stop = denied(req);
  if (stop) return stop;

  try {
    const url = new URL(req.url);
    const days = clampDays(url.searchParams.get("days"), 7);
    const end = today();
    const start = shiftDate(end, -days + 1);

    const r = await notionQuery(SLEEP_DB, {
      filter: {
        and: [
          { property: "Long Date", date: { on_or_after: start } },
          { property: "Long Date", date: { on_or_before: end } },
          { property: "Nap", checkbox: { equals: false } },
        ],
      },
      sorts: [{ property: "Long Date", direction: "ascending" }],
      page_size: 100,
    });

    const nights = (r.results || []).map((page) => {
      const p = page.properties;
      return {
        date: dat(p["Long Date"]) || txt(p["Date"]),
        totalMin: num(p["Total Min"]),
        deepMin: num(p["Deep Min"]),
        lightMin: num(p["Light Min"]),
        remMin: num(p["REM Min"]),
        awakeMin: num(p["Awake Min"]),
        inBedMin: num(p["In Bed Min"]),
        needMin: num(p["Sleep Need Min"]),
        debtMin: num(p["Need From Debt Min"]),
        performance: num(p["Sleep Performance"]),
        efficiency: num(p["Sleep Efficiency"]),
        consistency: num(p["Sleep Consistency"]),
        restingHr: num(p["Resting HR"]),
        respiratoryRate: num(p["Respiratory Rate"]),
        cycles: num(p["Sleep Cycles"]),
        disturbances: num(p["Disturbances"]),
        start: dat(p["Start"]),
        end: dat(p["End"]),
        scoreState: sel(p["Score State"]),
      };
    });

    return json({ days, nights });
  } catch (err) {
    return json({ error: err.message }, 500);
  }
};

export const config = { path: "/api/sleep-data" };

// =====================================================================
// /api/health-data — l instantane du jour.
//
// Source : la ligne Journal de la date demandee (par defaut aujourd hui,
// heure de Bruxelles). Une valeur absente sort a null et le widget
// affiche un tiret : on ne remplace jamais une absence par zero.
// =====================================================================

import { denied, json, notionQuery, num, txt, sel, dat, JOURNAL_DB, today, shiftDate } from "./_shared.mjs";

async function journalRow(date) {
  const r = await notionQuery(JOURNAL_DB, {
    filter: { property: "Date", date: { equals: date } },
    page_size: 1,
  });
  return (r.results || [])[0] || null;
}

function extract(page) {
  const p = page.properties;
  return {
    // WHOOP — etat du corps
    recovery: num(p["Recovery"]),
    strain: num(p["Strain"]),
    hrv: num(p["HRV"]),
    restingHr: num(p["Resting HR"]),
    spo2: num(p["SpO2"]),
    skinTemp: num(p["Skin Temp"]),
    respiratoryRate: num(p["Respiratory Rate"]),
    dayCalories: num(p["Day Calories"]),

    // WHOOP — sommeil (agregat de la nuit, siestes a part)
    sleepMin: num(p["Sleep Duration Min"]),
    napMin: num(p["Nap Duration Min"]),
    sleepDebtMin: num(p["Sleep Debt"]),
    sleepPerformance: num(p["Sleep Performance"]),
    sleepEfficiency: num(p["Sleep Efficiency"]),
    sleepConsistency: num(p["Sleep Consistency"]),

    // YAZIO — nutrition
    calories: num(p["Calories"]),
    caloriesGoal: num(p["Calories Goal"]),
    protein: num(p["Protein"]),
    proteinGoal: num(p["Protein Goal"]),
    carbs: num(p["Carbs"]),
    carbsGoal: num(p["Carbs Goal"]),
    fat: num(p["Fat"]),
    fatGoal: num(p["Fat Goal"]),

    // Sources externes (pas encore alimentees : voir README, phase 2)
    weight: num(p["Weight"]),
    steps: num(p["Steps"]),

    scoreState: sel(p["Score State"]),
    provider: sel(p["Provider"]),
    cycleStart: dat(p["Cycle Start"]),
    comment: txt(p["Comment"]),
  };
}

export default async (req) => {
  const stop = denied(req);
  if (stop) return stop;

  try {
    const url = new URL(req.url);
    const raw = url.searchParams.get("date");
    const date = /^\d{4}-\d{2}-\d{2}$/.test(raw || "") ? raw : today();

    const page = await journalRow(date);
    if (!page) {
      return json({ date, found: false });
    }

    const data = extract(page);
    data.date = date;
    data.found = true;

    // Variation de poids : seulement si les deux mesures existent vraiment.
    data.weightChange = null;
    if (data.weight != null) {
      const prev = await journalRow(shiftDate(date, -1));
      const pw = prev ? num(prev.properties["Weight"]) : null;
      if (pw != null) data.weightChange = Math.round((data.weight - pw) * 10) / 10;
    }

    return json(data);
  } catch (err) {
    return json({ error: err.message }, 500);
  }
};

export const config = { path: "/api/health-data" };

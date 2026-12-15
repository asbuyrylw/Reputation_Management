// Reputation score: the engine measures goal_alignment on a −1..+1 axis, which isn't
// intuitive. We present it as a 0–100 score plus a plain-language band. 50 = neutral (the
// AI is even-handed or simply has no information), <50 leans unfavorable, >50 leans favorable.

export type RepTone = "red" | "orange" | "gray" | "green" | "emerald";

export function repScore(goalAlignment: number | null | undefined): number | null {
  if (goalAlignment == null || Number.isNaN(goalAlignment)) return null;
  return Math.round(((goalAlignment + 1) / 2) * 100);
}

export function repBand(score: number | null | undefined): { label: string; tone: RepTone } {
  if (score == null) return { label: "—", tone: "gray" };
  if (score < 20) return { label: "Poor", tone: "red" };
  if (score < 40) return { label: "Weak", tone: "orange" };
  if (score < 60) return { label: "Neutral", tone: "gray" };
  if (score < 80) return { label: "Strong", tone: "green" };
  return { label: "Excellent", tone: "emerald" };
}

const TONE_CLASSES: Record<RepTone, string> = {
  red: "text-rose-700 bg-rose-50 border-rose-200",
  orange: "text-orange-700 bg-orange-50 border-orange-200",
  gray: "text-slate-600 bg-slate-100 border-slate-200",
  green: "text-emerald-700 bg-emerald-50 border-emerald-200",
  emerald: "text-emerald-700 bg-emerald-50 border-emerald-200",
};

export function repClasses(score: number | null | undefined): string {
  return TONE_CLASSES[repBand(score).tone];
}

// Canonical dashboard score selector — computed ONCE from the run series and consumed by every
// dashboard card so the headline score + its deltas can never drift between surfaces. `score` is
// the single 0–100 AI Reputation Score (repScore of the latest goal_alignment); `deltaVsLast`
// compares the latest two audits; `deltaSinceStart` compares the latest to the first.
export interface ScoreChangeLite {
  delta: number | null;
  ci: number | null;
  verdict: "up" | "down" | "noise" | "insufficient";
  shared_cells: number;
}

// An answer about a same-named but DIFFERENT business is left out of the score, so it must never be
// listed or shown as a bad score for this one.
export function isScored(a: { failed?: boolean | null; goal_alignment: number | null; entity_confusion?: boolean | null }): boolean {
  return !a.failed && a.goal_alignment != null && a.entity_confusion !== true;
}

// The name-only question ("What is X?"): asked each audit, never part of the score.
export interface NameCheck {
  prompt: string;
  engines: Record<string, { recognized: boolean; wrong_business: boolean; excerpt?: string }>;
}

export function nameCheckText(n: NameCheck | null | undefined): string | null {
  const v = Object.values(n?.engines ?? {});
  if (!n || v.length === 0) return null;
  const knew = v.filter((x) => x.recognized).length;
  return `Asked only “${n.prompt}” (not scored): ${knew} of ${v.length} AI engine${v.length === 1 ? "" : "s"} knew it was you.`;
}

export interface DashboardScore {
  newBaseline: boolean; // first audit after the questions were reworded: earlier scores don't compare
  nameCheck: NameCheck | null;
  score: number | null;
  band: { label: string; tone: RepTone };
  deltaVsLast: number | null;
  deltaSinceStart: number | null;
  ci: number | null; // ± points: the noise range on the latest score
  change: ScoreChangeLite | null; // like-for-like verdict vs the previous audit
  setupChanges: string[]; // engines/models/grader/question set that changed since the last audit
  branded: SubScoreLite | null; // searches that name the business
  unbranded: SubScoreLite | null; // searches that don't
  asOf: string | null; // date of the audit the score comes from
  engines: string[]; // engines that audit covered
}

export interface SubScoreLite {
  score: number | null;
  ci: number | null;
  n_cells: number;
}

type SeriesLike = {
  new_baseline?: boolean;
  name_check?: NameCheck | null;
  goal_alignment: number | null;
  date?: string;
  engines?: string[];
  score_ci?: number | null;
  change?: ScoreChangeLite | null;
  setup_changes?: string[];
  branded?: SubScoreLite;
  unbranded?: SubScoreLite;
};

// One plain-language line for the latest change: real move, within noise, or not comparable.
export function changeText(c: ScoreChangeLite | null | undefined): { text: string; tone: "good" | "alert" | "flat" } | null {
  if (!c) return null;
  if (c.verdict === "up" || c.verdict === "down") {
    const up = c.verdict === "up";
    return { text: `${up ? "Up" : "Down"} ${Math.abs(c.delta ?? 0)} pts vs last audit — a real change`, tone: up ? "good" : "alert" };
  }
  if (c.verdict === "noise") return { text: `No real change since the last audit (moves within ±${c.ci ?? 0} pts are noise)`, tone: "flat" };
  return { text: "Not comparable to the last audit — too few of the same questions and engines", tone: "flat" };
}

export function dashboardScore(series: SeriesLike[] | null | undefined): DashboardScore {
  const s = series ?? [];
  const at = (i: number) => (i >= 0 && i < s.length ? repScore(s[i]?.goal_alignment ?? null) : null);
  const lastIdx = s.length - 1;
  const score = at(lastIdx);
  const prev = at(lastIdx - 1);
  const newBaseline = s[lastIdx]?.new_baseline === true;
  let start = 0;
  s.forEach((p, i) => { if (p.new_baseline) start = i; });
  const first = at(start);
  return {
    newBaseline,
    nameCheck: s[lastIdx]?.name_check ?? null,
    score,
    band: repBand(score),
    deltaVsLast: score != null && prev != null && !newBaseline ? score - prev : null,
    deltaSinceStart: score != null && first != null && lastIdx > start ? score - first : null,
    ci: s[lastIdx]?.score_ci ?? null,
    change: s[lastIdx]?.change ?? null,
    setupChanges: s[lastIdx]?.setup_changes ?? [],
    branded: s[lastIdx]?.branded ?? null,
    unbranded: s[lastIdx]?.unbranded ?? null,
    asOf: s[lastIdx]?.date || null,
    engines: s[lastIdx]?.engines ?? [],
  };
}

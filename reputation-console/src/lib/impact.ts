// How a task's expected impact is SHOWN. A number is a claim, so it appears only when it was measured from
// audit results. Everything else is a built-in estimate per task type, good for ordering tasks and nothing
// more, so it shows as a word. (Client feedback, Dec 2026: "says 1.5 points but it doesn't update".)
const MEASURED = new Set(["this client", "measured from your results", "cross-client"]);

export const isMeasured = (basis?: string | null) => !!basis && MEASURED.has(basis);

export const IMPACT_HIGH = 3;
export const IMPACT_MEDIUM = 2;

export function impactText(points?: number | null, basis?: string | null): string | null {
  if (points == null || points <= 0) return null;
  if (isMeasured(basis)) return `≈ +${points.toFixed(1)} pts`;
  return points >= IMPACT_HIGH ? "High priority" : points >= IMPACT_MEDIUM ? "Medium priority" : "Lower priority";
}

export function impactTitle(basis?: string | null): string {
  if (basis === "cross-client") return "Estimated from measured results across clients";
  return isMeasured(basis)
    ? "Estimated from this business's own audit results"
    : "Our estimate for this type of task, used to order the list. It is not a promised score change.";
}

export const SCORE_UPDATES_NOTE =
  "Your score is measured, not added up from tasks. It updates at the next audit, when the AI engines are asked again.";

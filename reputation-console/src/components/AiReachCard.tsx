"use client";

// Phase 5: "Can the AI engines reach your content?" -- per-crawler access (robots.txt + CDN/firewall),
// llms.txt / sitemap, and whether each published page actually loads, is indexable and is in Google.
// Plain-language first; the per-crawler table sits behind a disclosure.

import { Card } from "./ui";
import { RunJobButton } from "./RunJobButton";
import { useAiReach } from "@/lib/hooks";
import type { AiReach } from "@/lib/types";

const KIND_LABEL: Record<string, string> = {
  search: "AI search / answer index",
  user: "Live fetch for a user's question",
  training: "Model training",
};

export function AiReachCard({ businessId }: { businessId: number | null }) {
  const q = useAiReach(businessId);
  const r = (q.data ?? {}) as AiReach;
  const s = r.summary;
  const bots = r.site?.bots ?? {};
  const blockedNow = [...(s?.search_bots_blocked ?? []), ...(s?.user_bots_blocked ?? [])];
  const problems = (s?.problems ?? []).filter((p) => p.severity !== "decision");
  const decision = (s?.problems ?? []).find((p) => p.severity === "decision");

  return (
    <Card>
      <div className="mb-2 flex items-center justify-between gap-3">
        <div>
          <div className="eyebrow">Can AI engines reach your content?</div>
          {r.checked_at && <div className="text-xs text-ink-4">Checked {r.checked_at.slice(0, 10)}</div>}
        </div>
        <RunJobButton businessId={businessId} jobType="ai_reach" label="Check now" pendingLabel="Checking…" variant="secondary" />
      </div>
      {!s ? (
        <p className="text-sm text-ink-3">Not checked yet. The check is free: it fetches your site the way ChatGPT, Claude, Perplexity and Google do.</p>
      ) : (
        <div className="space-y-3 text-sm">
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
            <Stat label="AI search crawlers" value={blockedNow.length ? `${blockedNow.length} blocked` : "All allowed"} bad={blockedNow.length > 0} />
            <Stat label="Published pages live" value={s.inconclusive ? "Unknown — checker blocked" : `${s.pages_live} of ${s.pages_total}`} bad={!s.inconclusive && s.pages_live < s.pages_total} />
            <Stat label="In Google's index" value={`${s.pages_google_indexed} of ${s.pages_total}`} bad={s.pages_total > 0 && s.pages_google_indexed < s.pages_live} />
          </div>
          {problems.length > 0 && (
            <ul className="space-y-1.5">
              {problems.map((p, i) => (
                <li key={i} className="rounded-lg border border-line p-2">
                  <div className={p.severity === "high" ? "font-medium text-rose-700" : p.severity === "info" ? "font-medium text-ink-2" : "font-medium text-amber-700"}>{p.problem}</div>
                  {p.url && <div className="truncate font-mono text-xs text-ink-4">{p.url}</div>}
                  <div className="text-ink-3">{p.fix}</div>
                </li>
              ))}
            </ul>
          )}
          {decision && (
            <div className="rounded-lg bg-slate-50 p-2 text-ink-3">
              <span className="font-medium text-ink-2">Your call: </span>{decision.problem}. {decision.fix}
            </div>
          )}
          <details>
            <summary className="cursor-pointer text-xs text-ink-4">Per-crawler detail</summary>
            <table className="mt-2 w-full text-xs">
              <thead><tr className="text-left text-ink-4"><th>Crawler</th><th>Used for</th><th>robots.txt</th><th>Firewall</th></tr></thead>
              <tbody>
                {Object.entries(bots).map(([name, b]) => (
                  <tr key={name} className="border-t border-line">
                    <td className="py-1 font-mono">{name}</td>
                    <td>{KIND_LABEL[b.kind] ?? b.kind}</td>
                    <td className={b.robots_allowed ? "text-emerald-700" : "text-rose-700"}>{b.robots_allowed ? "allowed" : "blocked"}</td>
                    <td className={b.firewall_blocked ? "text-rose-700" : "text-ink-3"}>{b.firewall_status == null ? "—" : b.firewall_blocked ? `blocked (${b.firewall_status})` : "ok"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </details>
        </div>
      )}
    </Card>
  );
}

function Stat({ label, value, bad }: { label: string; value: string; bad?: boolean }) {
  return (
    <div className="rounded-lg border border-line p-2">
      <div className="text-xs text-ink-4">{label}</div>
      <div className={`font-semibold ${bad ? "text-rose-700" : "text-ink"}`}>{value}</div>
    </div>
  );
}

"use client";

// v2 redesign — the flagship dashboard top: dark GOAL BANNER, a score-hero (big Fraunces gauge +
// path-to-goal) beside the worst answers, and the TWO GOALS row (AI reputation + local page-1).
// Faithful to the provided design HTML; wired to real data via props.

import Link from "next/link";
import type { ReactNode } from "react";
import type { Answer, LocalSeoGoal, CompareResult, LocalRankSummary, ShareOfVoice, WorkOrder } from "@/lib/types";
import { changeText, nameCheckText, repBand, repScore, type NameCheck, type ScoreChangeLite, type SubScoreLite } from "@/lib/repScore";

type WeakQ = { prompt?: string; addressed_by?: string };
const _norm = (s?: string | null) => (s || "").toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
// The task that fixes a given bad answer — matched by the query it targets, or the topic that
// addresses it — so "Fix this" deep-links to the exact task instead of the generic plan page.
export function fixHrefForAnswer(a: Answer, workOrders?: WorkOrder[], weak?: WeakQ[]): string {
  const wos = workOrders ?? [];
  const p = _norm(a.prompt);
  const sq = (w: WorkOrder) => _norm((w.gap_specifics as { source_query?: string } | undefined)?.source_query);
  let wo = wos.find((w) => p && sq(w) === p);
  if (!wo && weak?.length) {
    const topic = _norm(weak.find((w) => _norm(w.prompt) === p)?.addressed_by);
    if (topic) wo = wos.find((w) => sq(w) === topic || _norm(w.title).includes(topic));
  }
  return wo ? `/content/work-orders#wo-${wo.id}` : "/gaps";
}
import { engineLabel } from "@/lib/engines";

const fmtDate = (d?: string | null) => {
  if (!d) return "—";
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(d);
  if (!m) return d;
  return new Date(`${d.slice(0, 10)}T00:00:00`).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
};
// Score color: weak = burnt-orange (design), amber mid, emerald strong.
const scoreColor = (s: number | null) => (s == null ? "#94A3B8" : s >= 60 ? "#059669" : s >= 40 ? "#D97706" : "#E0672E");

export function GoalBanner({ goalText, aiTarget, aiDate, localDate }: {
  goalText?: string; aiTarget: number | null; aiDate?: string | null; localDate?: string | null;
}) {
  return (
    <div className="mb-5 flex flex-wrap items-center gap-6 rounded-[18px] bg-linear-to-br from-ink to-[#1E293B] p-5 px-6 shadow-[0_2px_4px_rgba(15,23,42,0.05),0_12px_32px_-10px_rgba(15,23,42,0.14)]">
      <div className="min-w-[280px] flex-1">
        <div className="mb-[7px] font-mono text-[11px] uppercase tracking-[0.14em] text-sky-300">Your goal</div>
        {goalText ? (
          <div className="text-[15px] leading-relaxed text-slate-200">{goalText}</div>
        ) : (
          <div className="text-[15px] leading-relaxed text-slate-300">Be the accurate, trusted answer when AI assistants describe your business.</div>
        )}
      </div>
      <div className="flex shrink-0 gap-3.5">
        <div className="min-w-[120px] rounded-[12px] border border-white/10 bg-white/[0.07] px-[18px] py-3.5 text-center">
          <div className="mb-1.5 font-mono text-[10px] uppercase tracking-[0.06em] text-slate-400">Target AI score</div>
          <div className="font-display text-[26px] font-semibold leading-none tracking-[-0.02em] text-white">
            {aiTarget ?? "—"}<span className="text-[15px] text-slate-400">/100</span>
          </div>
          {aiDate && <div className="mt-[5px] font-mono text-[10px] text-sky-300">by {fmtDate(aiDate)}</div>}
        </div>
        <div className="min-w-[120px] rounded-[12px] border border-white/10 bg-white/[0.07] px-[18px] py-3.5 text-center">
          <div className="mb-1.5 font-mono text-[10px] uppercase tracking-[0.06em] text-slate-400">Local SEO</div>
          <div className="font-display text-[26px] font-semibold leading-none tracking-[-0.02em] text-white">Page&nbsp;1</div>
          {localDate && <div className="mt-[5px] font-mono text-[10px] text-sky-300">by {fmtDate(localDate)}</div>}
        </div>
      </div>
    </div>
  );
}

function ScoreGauge({ score }: { score: number | null }) {
  const s = Math.max(0, Math.min(100, score ?? 0));
  const R = 80;
  const C = 2 * Math.PI * R;
  const off = C * (1 - s / 100);
  const col = scoreColor(score);
  return (
    <div className="relative h-[190px] w-[190px] shrink-0">
      <svg width="190" height="190" viewBox="0 0 190 190" className="-rotate-90">
        <circle cx="95" cy="95" r={R} fill="none" stroke="#EEF0F4" strokeWidth="15" />
        <circle cx="95" cy="95" r={R} fill="none" stroke={col} strokeWidth="15" strokeLinecap="round" strokeDasharray={C} strokeDashoffset={off} style={{ transition: "stroke-dashoffset .7s cubic-bezier(0.22,1,0.36,1)" }} />
      </svg>
      <div className="absolute inset-0 flex flex-col items-center justify-center">
        <div className="font-display text-[64px] font-semibold leading-[.9] tracking-[-0.02em]" style={{ color: col }}>{score ?? "—"}</div>
        <div className="mt-1 font-mono text-[14px] text-ink-4">/ 100</div>
      </div>
    </div>
  );
}

function worstReason(a: Answer): string {
  if (a.awareness === false) return "AI doesn't know your business here";
  if (a.mentions_contested) return "AI raises a concern about you";
  return "AI leans unfavorable here";
}

// The score card — gauge + band + delta + path-to-goal bar with ETA. Reused by the dashboard
// ScoreHero (beside the worst answers) and the AI Visibility overview (beside "what it means").
export function ScorePanel({ score, delta, goalScore, aiDate, aiMonths, eyebrow = "AI Reputation Score", ci, change, setupChanges, branded, unbranded, asOf, engines, newBaseline, nameCheck }: {
  newBaseline?: boolean; nameCheck?: NameCheck | null;
  score: number | null; delta?: number | null; goalScore: number | null;
  aiDate?: string | null; aiMonths?: number | null; eyebrow?: string;
  ci?: number | null; change?: ScoreChangeLite | null; setupChanges?: string[];
  branded?: SubScoreLite | null; unbranded?: SubScoreLite | null;
  asOf?: string | null; engines?: string[];
}) {
  const ct = changeText(change);
  const nc = nameCheckText(nameCheck);
  const sub = (x?: SubScoreLite | null) => (x && x.score != null ? `${x.score}${x.ci ? ` ± ${x.ci}` : ""}` : null);
  const bTxt = sub(branded), uTxt = sub(unbranded);
  const band = repBand(score);
  const col = scoreColor(score);
  const fillPct = score != null ? Math.max(2, Math.min(100, score)) : 0;
  const gap = score != null && goalScore != null ? Math.max(0, goalScore - score) : null;
  return (
    <div className="relative overflow-hidden rounded-[18px] border border-line bg-card p-7 px-[30px] shadow-[0_1px_2px_rgba(15,23,42,0.04),0_4px_16px_-6px_rgba(15,23,42,0.08)]">
      <div className="flex items-center gap-[30px]">
        <ScoreGauge score={score} />
        <div className="flex flex-1 flex-col gap-[11px]">
          <div className="eyebrow">{eyebrow}</div>
          {(asOf || (engines && engines.length > 0)) && (
            <div className="font-mono text-[12px] text-ink-4">
              {asOf ? `From the audit on ${fmtDate(asOf)}` : "Latest audit"}
              {engines && engines.length > 0 ? ` · ${engines.length} AI engine${engines.length === 1 ? "" : "s"}: ${engines.map(engineLabel).join(", ")}` : ""}
            </div>
          )}
          <span className="inline-flex items-center gap-1.5 self-start rounded-full px-[11px] py-[5px] font-mono text-[12px] font-semibold uppercase tracking-[0.04em]" style={{ background: `${col}1a`, color: col }}>
            {band.label}{score != null && ci != null && ci > 0 ? <span className="normal-case opacity-80" title="95% range: asking the same questions again would land within this range">· {score} ± {ci}</span> : null}
          </span>
          {ct ? (
            <span className={`inline-flex items-center gap-1.5 self-start rounded-full px-[11px] py-[5px] font-mono text-[12px] font-semibold tracking-[0.02em] ${ct.tone === "good" ? "bg-good-bg text-good" : ct.tone === "alert" ? "bg-alert-bg text-alert" : "bg-line text-ink-3"}`}>
              {ct.tone === "good" ? "▲ " : ct.tone === "alert" ? "▼ " : ""}{ct.text}
            </span>
          ) : delta != null && Math.abs(delta) >= 0.5 && (
            <span className={`inline-flex items-center gap-1.5 self-start rounded-full px-[11px] py-[5px] font-mono text-[12px] font-semibold uppercase tracking-[0.04em] ${delta >= 0 ? "bg-good-bg text-good" : "bg-alert-bg text-alert"}`}>
              {delta >= 0 ? "▲" : "▼"} {Math.abs(delta)} pts vs last audit
            </span>
          )}
          {bTxt && uTxt && (
            <div className="flex flex-wrap gap-x-4 gap-y-1 font-mono text-[12.5px] text-ink-3">
              <span title="Questions that name your business">When asked about you by name: <b className="text-ink-2">{bTxt}</b></span>
              <span title="Category and 'best X near me' questions that don't name you">When customers search the category: <b className="text-ink-2">{uTxt}</b></span>
            </div>
          )}
          {newBaseline && (
            <div className="text-[12.5px] leading-snug text-ink-3"><b className="font-semibold text-ink-2">New starting point.</b> The audit questions now say which business is meant, so this score shouldn&apos;t be compared with earlier ones.</div>
          )}
          {nc && <div className="text-[12.5px] leading-snug text-ink-4">{nc}</div>}
          {setupChanges && setupChanges.length > 0 && (
            <div className="text-[12.5px] leading-snug text-ink-4">Setup changed since the last audit: {setupChanges.join("; ")}. The change above compares only the questions and engines both audits had.</div>
          )}
          <div className="text-[14px] leading-relaxed text-ink-3">How favorably AI assistants describe you, averaged across engines. <b className="font-semibold text-ink-2">The indigo marker below is your goal — {goalScore ?? "—"}.</b></div>
        </div>
      </div>
      <div className="mt-6 border-t border-line pt-[22px]">
        <div className="mb-3 flex items-baseline justify-between"><span className="eyebrow">Path to goal</span><span className="font-mono text-[13px] font-semibold text-indigo-strong">GOAL {goalScore ?? "—"}</span></div>
        <div className="relative h-[11px] overflow-hidden rounded-full bg-line">
          <div className="absolute inset-y-0 left-0 rounded-full" style={{ width: `${fillPct}%`, background: `linear-gradient(90deg, ${col}, #EBA46A)` }} />
          {goalScore != null && <div className="absolute -top-[3px] h-[17px] w-[3px] rounded-[2px] bg-indigo" style={{ left: `${goalScore}%` }} />}
        </div>
        <div className="mt-[9px] flex justify-between font-mono text-[12px] text-ink-4"><span>0</span><span>you · {score ?? "—"}</span><span>100</span></div>
        {aiDate && (
          <div className="mt-4 flex items-center gap-[9px] text-[14px] text-ink-3">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} className="h-[15px] w-[15px] text-indigo"><circle cx="12" cy="12" r="9" /><path d="M12 7v5l3 2" /></svg>
            <span>On current pace, you reach <b className="font-mono font-semibold text-ink-2">{goalScore}</b> by <b className="font-mono font-semibold text-ink-2">{fmtDate(aiDate)}</b>{aiMonths ? ` — ~${aiMonths} months` : ""}{gap != null ? ` · ${gap} pts to close` : ""}.</span>
          </div>
        )}
      </div>
    </div>
  );
}

// Worst-answers list — the loudest damaging answers. Reused by the dashboard hero + AI overview.
export function WorstAnswersPanel({ worst, limit = 2, workOrders, weak }: { worst: Answer[]; limit?: number; workOrders?: WorkOrder[]; weak?: WeakQ[] }) {
  return (
    <div className="flex flex-col rounded-[18px] border border-line bg-card p-[22px] shadow-[0_1px_2px_rgba(15,23,42,0.04),0_4px_16px_-6px_rgba(15,23,42,0.08)]">
      <div className="mb-[3px] font-mono text-[11px] uppercase tracking-[0.14em] text-alert">Needs attention · loudest now</div>
      <h2 className="mb-1 font-display text-[18px] font-semibold tracking-[-0.01em] text-ink">What AI says worst about you</h2>
      <div className="mb-3.5 text-[13px] text-ink-3">The answers doing the most damage.</div>
      {worst.length === 0 ? (
        <div className="text-[13px] text-ink-4">No scored answers yet — run an audit.</div>
      ) : (
        worst.slice(0, limit).map((a) => {
          const sc = repScore(a.goal_alignment);
          const snip = (a.answer_text ?? "").slice(0, 120);
          return (
            <div key={a.id} className="mb-2.5 rounded-r-[12px] border-l-[3px] border-alert bg-alert-bg px-3.5 py-3 last:mb-0">
              <div className="mb-[7px] flex items-center gap-2">
                <span className="rounded-[5px] border border-line-2 bg-white px-[7px] py-0.5 font-mono text-[10px] font-semibold uppercase tracking-[0.05em] text-ink-2">{engineLabel(a.engine)}</span>
                {sc != null && <span className="font-mono text-[10px] font-semibold text-alert">{sc}/100 · {worstReason(a)}</span>}
              </div>
              <div className="mb-1.5 text-[14px] font-semibold leading-snug text-ink">“{a.prompt}”</div>
              {snip && <div className="relative pl-[22px] text-[13.5px] italic leading-relaxed text-ink-2 before:absolute before:left-1.5 before:top-0 before:font-semibold before:not-italic before:text-ink-4 before:content-['~']">“{snip}…”</div>}
              <Link href={fixHrefForAnswer(a, workOrders, weak)} className="mt-2 inline-flex items-center gap-1 font-mono text-[11px] font-semibold text-indigo hover:text-indigo-strong">Fix this →</Link>
            </div>
          );
        })
      )}
      <div className="mt-3.5">
        <Link href="/gaps" className="flex h-[34px] w-full items-center justify-center gap-1.5 rounded-[10px] bg-indigo px-[13px] text-[13.5px] font-semibold text-white shadow-[0_4px_14px_-4px_rgba(79,70,229,0.5)] hover:bg-indigo-strong">See all gaps &amp; fixes</Link>
      </div>
    </div>
  );
}

export function ScoreHero({ score, delta, goalScore, aiDate, aiMonths, worst, workOrders, weak, ci, change, setupChanges, branded, unbranded, asOf, engines, newBaseline, nameCheck }: {
  newBaseline?: boolean; nameCheck?: NameCheck | null;
  ci?: number | null; change?: ScoreChangeLite | null; setupChanges?: string[];
  branded?: SubScoreLite | null; unbranded?: SubScoreLite | null;
  asOf?: string | null; engines?: string[];
  score: number | null; delta?: number | null; goalScore: number | null;
  aiDate?: string | null; aiMonths?: number | null; worst: Answer[]; workOrders?: WorkOrder[]; weak?: WeakQ[];
}) {
  return (
    <section className="mb-5 grid grid-cols-1 gap-5 lg:grid-cols-[1.55fr_1fr]">
      <ScorePanel score={score} delta={delta} goalScore={goalScore} aiDate={aiDate} aiMonths={aiMonths} ci={ci} change={change} setupChanges={setupChanges} branded={branded} unbranded={unbranded} asOf={asOf} engines={engines} newBaseline={newBaseline} nameCheck={nameCheck} />
      <WorstAnswersPanel worst={worst} workOrders={workOrders} weak={weak} />
    </section>
  );
}


/** Share of the way from where the business STARTED to the goal (0-100). Measuring from zero made a
 *  neutral 50 look like 62% done against a goal of 80. Without a known start, falls back to now/goal. */
export function progressPct(now: number | null | undefined, goal: number | null | undefined,
                            start?: number | null): number {
  if (now == null || !goal) return 0;
  if (start != null && goal > start) return Math.round(Math.max(0, Math.min(100, ((now - start) / (goal - start)) * 100)));
  return Math.round(Math.max(0, Math.min(100, (now / goal) * 100)));
}

function GoalCard({ tone, icon, title, now, target, targetLabel, fillPct, targetMark, date, months, offTrack, status, capped }: {
  tone: "score" | "indigo"; icon: ReactNode; title: string; now: string; target: string;
  targetLabel: string; fillPct: number; targetMark: number; date?: string | null; months?: number | null; offTrack?: boolean;
  status?: string; capped?: boolean;   // capped: the date is the longest we show, not a forecast
}) {
  const grad = tone === "score" ? "linear-gradient(90deg,var(--score),#EBA46A)" : "linear-gradient(90deg,var(--indigo),#7C74F0)";
  return (
    <div className="rounded-[18px] border border-line bg-card p-5 px-6 shadow-[0_1px_2px_rgba(15,23,42,0.04),0_4px_16px_-6px_rgba(15,23,42,0.08)]">
      <div className="mb-4 flex items-center gap-2.5">
        <div className={`grid h-[30px] w-[30px] shrink-0 place-items-center rounded-[9px] ${tone === "score" ? "bg-score-bg text-score" : "bg-indigo-050 text-indigo"}`}>{icon}</div>
        <b className="font-mono text-[12px] font-semibold uppercase tracking-[0.08em] text-ink-3">{title}</b>
      </div>
      <div className="mb-3.5 flex items-baseline gap-3">
        <span className="font-display text-[32px] font-semibold leading-none tracking-[-0.02em]" style={{ color: "var(--score)" }}>{now}</span>
        <span className="text-[18px] text-ink-4">→</span>
        <span className="font-display text-[24px] font-semibold tracking-[-0.02em] text-indigo-strong">{target} <small className="font-mono text-[12px] font-normal text-ink-4">{targetLabel}</small></span>
      </div>
      <div className="relative mb-2.5 h-[9px] overflow-hidden rounded-full bg-line">
        <i className="block h-full rounded-full" style={{ width: `${fillPct}%`, background: grad }} />
        <span className="absolute -top-[3px] h-[15px] w-[3px] rounded-[2px] bg-indigo" style={{ left: `${targetMark}%` }} />
      </div>
      {offTrack && (
        <div className="text-[14px] font-medium text-amber">
          {status ?? (date ? "Behind plan — the date below has slipped." : "Not on track — measured progress is flat, so no date yet.")}
        </div>
      )}
      {!date && !offTrack && (
        <div className="text-[14px] text-ink-3">No date yet — the next measurement should settle it.</div>
      )}
      {date && (
        <div className="flex items-center gap-2 text-[14px] text-ink-3">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} className="h-[15px] w-[15px] shrink-0 text-indigo"><circle cx="12" cy="12" r="9" /><path d="M12 7v5l3 2" /></svg>
          <span>Est. reached <b className="font-mono font-semibold text-ink-2">{fmtDate(date)}{capped ? " or later" : ""}</b>{months ? ` · ~${months}${capped ? "+" : ""} months` : ""}</span>
        </div>
      )}
    </div>
  );
}

export function TwoGoals({ score, goalScore, aiDate, aiMonths, localGoal, aiOffTrack, aiStatus, aiStart, aiCapped }: {
  score: number | null; goalScore: number | null; aiDate?: string | null; aiMonths?: number | null; localGoal?: LocalSeoGoal; aiOffTrack?: boolean;
  aiStatus?: string; aiStart?: number | null; aiCapped?: boolean;
}) {
  const localNow = localGoal?.current_page_one_rate;
  const localOffTrack = localGoal?.on_track === false;
  const localExp = localGoal?.projection?.expected;
  const localStartPct = localGoal?.start_page_one_rate != null ? Math.round(localGoal.start_page_one_rate * 100) : null;
  // the target comes from the backend (LOCAL_SEO target is env-tunable), never a hardcoded 80%
  const localTargetPct = Math.round((localGoal?.target_page_one_rate ?? 0.8) * 100);
  const localPct = localNow != null ? Math.round(localNow * 100) : null;
  return (
    <>
      <div className="mx-0.5 mb-3.5 mt-2 flex items-baseline gap-3">
        <h2 className="font-display text-[21px] font-semibold tracking-[-0.01em] text-ink">Your two goals</h2>
        <span className="text-[14px] text-ink-4">the finish lines everything else is measured against</span>
      </div>
      <div className="mb-[26px] grid grid-cols-1 gap-5 lg:grid-cols-2">
        <GoalCard tone="score"
          icon={<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} className="h-4 w-4"><path d="M12 2l2.4 6.5L21 9l-5 4.5L17.5 21 12 17l-5.5 4L8 13.5 3 9l6.6-.5z" /></svg>}
          title={`AI Reputation · target ${goalScore ?? "—"}`}
          now={String(score ?? "—")} target={String(goalScore ?? "—")} targetLabel="goal"
          fillPct={progressPct(score, goalScore, aiStart)}
          targetMark={100} date={aiDate} months={aiMonths} offTrack={aiOffTrack} status={aiStatus} capped={aiCapped} />
        <GoalCard tone="indigo"
          icon={<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} className="h-4 w-4"><path d="M12 2C8 2 5 5 5 9c0 5 7 13 7 13s7-8 7-13c0-4-3-7-7-7z" /><circle cx="12" cy="9" r="2" /></svg>}
          title="Local SEO · reach page 1"
          now={localPct != null ? `${localPct}%` : "—"} target="Page 1" targetLabel={`${localTargetPct}% of searches`}
          fillPct={progressPct(localPct, localTargetPct, localStartPct)}
          targetMark={100} date={localExp?.target_date} months={localExp?.months ?? null} offTrack={localOffTrack}
          status={localGoal?.status} capped={localExp?.capped} />
      </div>
    </>
  );
}

// ---------------------------------------------------------------------------
// Section header — Fraunces h2 + note + optional right-aligned link. Reused by
// every dashboard section (and other v2 hub pages).
// ---------------------------------------------------------------------------
export function SecHead({ title, note, link }: { title: string; note?: string; link?: { label: string; href: string } }) {
  return (
    <div className="mx-0.5 mb-3.5 mt-2 flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <h2 className="font-display text-[21px] font-semibold tracking-[-0.01em] text-ink">{title}</h2>
        {note && <span className="text-[14px] text-ink-4">{note}</span>}
      </div>
      {link && (
        <Link href={link.href} className="inline-flex items-center gap-1 text-[13px] font-semibold text-indigo hover:text-indigo-strong">
          {link.label}
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} className="h-[13px] w-[13px]"><path d="M5 12h14M13 6l6 6-6 6" /></svg>
        </Link>
      )}
    </div>
  );
}

const ROW_TONE: Record<"good" | "trend" | "alert" | "next", { cls: string; icon: ReactNode }> = {
  good: { cls: "bg-good-bg text-good", icon: <path d="M20 6L9 17l-5-5" /> },
  trend: { cls: "bg-indigo-050 text-indigo", icon: <><path d="M3 17l6-6 4 4 8-8" /><path d="M21 7v5h-5" /></> },
  alert: { cls: "bg-alert-bg text-alert", icon: <><path d="M12 9v4M12 17h.01" /><path d="M10.3 3.9L1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z" /></> },
  next: { cls: "bg-indigo-050 text-indigo", icon: <path d="M13 2L3 14h9l-1 8 10-12h-9z" /> },
};

export type FrontRow = { tone: "good" | "trend" | "alert" | "next"; k: string; v: ReactNode };
export type FrontData = { icon: ReactNode; iconCls?: string; title: string; sub: string; score: number | null; rows: FrontRow[]; href: string; linkLabel: string };

function FrontCard({ d }: { d: FrontData }) {
  return (
    <div className="rounded-[18px] border border-line bg-card p-5 px-6 shadow-[0_1px_2px_rgba(15,23,42,0.04),0_4px_16px_-6px_rgba(15,23,42,0.08)]">
      <div className="mb-3 flex items-center gap-3 border-b border-line pb-3.5">
        <div className={`grid h-10 w-10 shrink-0 place-items-center rounded-[11px] ${d.iconCls ?? "bg-indigo-050 text-indigo"}`}>{d.icon}</div>
        <div className="min-w-0 flex-1">
          <b className="block text-[15px] font-semibold text-ink">{d.title}</b>
          <span className="text-[12.5px] text-ink-3">{d.sub}</span>
        </div>
        <div className="font-display text-[26px] font-semibold leading-none tracking-[-0.02em]" style={{ color: scoreColor(d.score) }}>
          {d.score ?? "—"}<span className="text-[15px] text-ink-4">/100</span>
        </div>
      </div>
      {d.rows.map((r, i) => (
        <div key={i} className="flex gap-2.5 py-2">
          <div className={`grid h-[26px] w-[26px] shrink-0 place-items-center rounded-lg ${ROW_TONE[r.tone].cls}`}>
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2.4} className="h-[15px] w-[15px]">{ROW_TONE[r.tone].icon}</svg>
          </div>
          <div className="min-w-0">
            <div className="mb-0.5 font-mono text-[10.5px] uppercase tracking-[0.06em] text-ink-4">{r.k}</div>
            <div className="text-[13.5px] leading-snug text-ink-2">{r.v}</div>
          </div>
        </div>
      ))}
      <div className="mt-2.5 border-t border-line pt-2.5">
        <Link href={d.href} className="inline-flex items-center gap-1 text-[13px] font-semibold text-indigo hover:text-indigo-strong">
          {d.linkLabel}
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} className="h-[13px] w-[13px]"><path d="M5 12h14M13 6l6 6-6 6" /></svg>
        </Link>
      </div>
    </div>
  );
}

export function TwoFronts({ ai, seo }: { ai: FrontData; seo: FrontData }) {
  return (
    <>
      <SecHead title="Your two fronts" note="where you are, what's working, and the next move — for each" />
      <div className="mb-[26px] grid grid-cols-1 gap-5 lg:grid-cols-2">
        <FrontCard d={ai} />
        <FrontCard d={seo} />
      </div>
    </>
  );
}

export type ActionItem = { rank: number; impact: string | null; impactTitle?: string; title: string; desc: string; cat: string; href?: string };

export function DoThisNext({ actions, approvalsCount, openTasksCount }: {
  actions: ActionItem[]; approvalsCount: number; openTasksCount: number;
}) {
  return (
    <>
      <SecHead title="Do this next" note="highest-impact moves to raise your score" link={{ label: "All tasks", href: "/content/work-orders" }} />
      {actions.length === 0 ? (
        <div className="rounded-[16px] border border-line bg-card p-6 text-center shadow-[0_1px_2px_rgba(15,23,42,0.04)]">
          <div className="text-[14.5px] font-semibold text-ink">No tasks in your plan yet</div>
          <div className="mx-auto mt-1 max-w-md text-[13px] text-ink-3">Turn a gap into a task and it&apos;ll show up here as your daily focus.</div>
          <Link href="/gaps" className="mt-3 inline-flex items-center gap-1 rounded-[10px] bg-indigo px-4 py-2 text-[13px] font-semibold text-white hover:bg-indigo-strong">See your gaps →</Link>
        </div>
      ) : (
      <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
        {actions.map((a) => (
          <Link key={a.rank} href={a.href ?? "/content/work-orders"} className="flex flex-col rounded-[16px] border border-line bg-card p-[18px] shadow-[0_1px_2px_rgba(15,23,42,0.04),0_4px_16px_-6px_rgba(15,23,42,0.08)] transition-all hover:-translate-y-0.5 hover:border-indigo hover:shadow-[0_2px_4px_rgba(15,23,42,0.05),0_12px_32px_-10px_rgba(15,23,42,0.14)]">
            <div className="mb-2.5 flex items-center justify-between">
              <div className="grid h-6 w-6 place-items-center rounded-lg bg-ink font-mono text-[12px] font-semibold text-white">{a.rank}</div>
              {a.impact != null && <span className="rounded-full bg-good-bg px-2 py-0.5 text-[11px] font-semibold text-good" title={a.impactTitle}>{a.impact}</span>}
            </div>
            <h3 className="mb-1.5 text-[15px] font-semibold leading-snug tracking-[-0.01em] text-ink">{a.title}</h3>
            <p className="mb-3 text-[13px] leading-relaxed text-ink-3">{a.desc}</p>
            <div className="mt-auto flex items-center gap-1.5 border-t border-line pt-2.5 font-mono text-[11px] uppercase tracking-[0.05em] text-ink-4">{a.cat}</div>
          </Link>
        ))}
      </div>
      )}
      <div className="mt-4 flex flex-wrap items-center gap-x-5 gap-y-2 rounded-[16px] bg-linear-to-br from-ink to-[#1E293B] px-5 py-4 text-slate-200 shadow-[0_2px_4px_rgba(15,23,42,0.05),0_12px_32px_-10px_rgba(15,23,42,0.14)]">
        <div className="grid h-8 w-8 shrink-0 place-items-center rounded-[9px] bg-white/10 text-sky-300">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} className="h-[17px] w-[17px]"><path d="M9 11l3 3L22 4" /><path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11" /></svg>
        </div>
        <div className="text-[14px]"><b className="font-semibold text-white">{approvalsCount} item{approvalsCount === 1 ? "" : "s"} waiting for approval</b> <span className="text-slate-400">— drafts ready to review &amp; post</span></div>
        <span className="text-[14px]"><span className="font-display text-[19px] font-semibold text-white">{openTasksCount}</span> <span className="text-slate-400">open tasks in your plan</span></span>
        <Link href="/content/drafts" className="ml-auto flex h-[34px] items-center rounded-[10px] bg-indigo px-4 text-[13.5px] font-semibold text-white hover:bg-indigo-strong">Review queue</Link>
      </div>
    </>
  );
}

const ordinal = (n: number) => (n % 10 === 1 && n % 100 !== 11 ? "st" : n % 10 === 2 && n % 100 !== 12 ? "nd" : n % 10 === 3 && n % 100 !== 13 ? "rd" : "th");

function Panel({ title, desc, link, children }: { title: string; desc: string; link?: { label: string; href: string }; children: ReactNode }) {
  return (
    <div className="rounded-[18px] border border-line bg-card p-5 px-[22px] shadow-[0_1px_2px_rgba(15,23,42,0.04),0_4px_16px_-6px_rgba(15,23,42,0.08)]">
      <div className="mb-1 flex items-center justify-between">
        <h3 className="font-display text-[16px] font-semibold tracking-[-0.01em] text-ink">{title}</h3>
        {link && (
          <Link href={link.href} className="inline-flex items-center gap-1 text-[12px] font-semibold text-indigo hover:text-indigo-strong">
            {link.label}<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} className="h-3 w-3"><path d="M5 12h14M13 6l6 6-6 6" /></svg>
          </Link>
        )}
      </div>
      <div className="mb-3.5 text-[12.5px] text-ink-3">{desc}</div>
      {children}
    </div>
  );
}

export function StandingAtAGlance({ sov, compare, local, gscConnected }: {
  sov?: ShareOfVoice | null; compare?: CompareResult; local?: LocalRankSummary | null; gscConnected: boolean;
}) {
  // Citation share-of-voice (owned/neutral/contested sum to 100) — the SAME source as the /rankings
  // detail this card links to, not the answer-level rates that can't be a valid pie.
  const _cls = sov?.by_classification;
  const owned = _cls?.owned?.share != null ? Math.round(_cls.owned.share * 100) : null;
  const contested = _cls?.contested?.share != null ? Math.round(_cls.contested.share * 100) : null;
  const neutral = _cls?.neutral?.share != null
    ? Math.round(_cls.neutral.share * 100)
    : (owned != null && contested != null ? Math.max(0, 100 - owned - contested) : null);
  const standings = (compare?.standings ?? []).slice().sort((a, b) => b.appearance_rate - a.appearance_rate);
  const maxRate = standings.length ? Math.max(...standings.map((s) => s.appearance_rate)) : 1;
  const rank = compare?.subject_rank ?? null;
  const field = compare?.field_size ?? standings.length;
  const p1 = local ? Math.round(local.page_one_rate * 100) : null;
  const mp = local ? Math.round(local.local_pack_rate * 100) : null;
  const avg = local?.avg_organic_rank;
  return (
    <>
      <SecHead title="Your standing at a glance" note="the signals behind the score" />
      <div className="mb-[26px] grid grid-cols-1 gap-5 lg:grid-cols-3">
        {/* Share of voice */}
        <Panel title="Who AI quotes about you" desc="Share of every source AI cites when it answers about you." link={{ label: "Details", href: "/rankings" }}>
          {owned == null ? (
            <div className="text-[13px] text-ink-4">No citations scored yet.</div>
          ) : (
            <>
              <div className="mb-3 flex h-8 overflow-hidden rounded-[9px] font-mono text-[11px] font-semibold text-white">
                {owned > 0 && <div className="grid place-items-center bg-indigo" style={{ width: `${Math.max(owned, 8)}%` }}>{owned}%</div>}
                <div className="grid place-items-center bg-slate-300 text-ink-2" style={{ width: `${Math.max(neutral ?? 0, 6)}%` }}>{neutral}%</div>
                {contested != null && contested > 0 && <div className="grid place-items-center bg-alert" style={{ width: `${Math.max(contested, 8)}%` }}>{contested}%</div>}
              </div>
              <div className="space-y-1.5">
                <SovRow color="bg-indigo" lbl="Owned" hint="you control" val={`${owned}%`} />
                <SovRow color="bg-slate-300" lbl="Neutral" hint="no side" val={`${neutral}%`} />
                <SovRow color="bg-alert" lbl="Contested" hint="critical · aim <5%" val={`${contested ?? 0}%`} valGood={(contested ?? 0) < 5} />
              </div>
            </>
          )}
        </Panel>
        {/* Vs rivals */}
        <Panel title="Vs. your rivals" desc="How often AI surfaces you in category questions." link={{ label: "Benchmark", href: "/competitors" }}>
          {standings.length === 0 ? (
            <div className="text-[13px] text-ink-4">Add competitors to benchmark your share.</div>
          ) : (
            <>
              {rank != null && (
                <div className="mb-3 flex items-baseline gap-2">
                  <span className="font-display text-[30px] font-semibold leading-none tracking-[-0.02em] text-ink">{rank}<span className="text-[18px] text-ink-4">{ordinal(rank)}</span></span>
                  <span className="text-[13px] text-ink-3">of {field} tracked</span>
                </div>
              )}
              <div className="space-y-2">
                {standings.slice(0, 4).map((s) => (
                  <div key={s.name} className={`flex items-center gap-2 ${s.is_subject ? "font-semibold" : ""}`}>
                    <span className="w-4 shrink-0 font-mono text-[11px] text-ink-4">{standings.indexOf(s) + 1}</span>
                    <span className={`min-w-0 flex-1 truncate text-[13px] ${s.is_subject ? "text-indigo-strong" : "text-ink-2"}`}>{s.name}</span>
                    <span className="h-1.5 w-[70px] shrink-0 overflow-hidden rounded-full bg-line"><i className={`block h-full rounded-full ${s.is_subject ? "bg-indigo" : "bg-slate-300"}`} style={{ width: `${maxRate ? Math.round((s.appearance_rate / maxRate) * 100) : 0}%` }} /></span>
                    <span className="w-9 shrink-0 text-right font-mono text-[11px] text-ink-3">{Math.round(s.appearance_rate * 100)}%</span>
                  </div>
                ))}
              </div>
            </>
          )}
        </Panel>
        {/* Local search */}
        <Panel title="Local Google search" desc="Where you land for nearby searches." link={{ label: "SEO", href: "/local-seo" }}>
          <div className="mb-3.5 grid grid-cols-3 gap-2">
            <Mini v={p1 != null ? `${p1}%` : "—"} k="On page 1" />
            <Mini v={mp != null ? `${mp}%` : "—"} k="Map pack" />
            <Mini v={avg != null ? `#${Math.round(avg)}` : "—"} k="Avg rank" />
          </div>
          {!gscConnected && (
            <div className="rounded-[11px] border border-amber/30 bg-amber-bg px-3 py-2.5">
              <div className="mb-1 flex items-center gap-1.5 text-[12.5px] font-semibold text-amber">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} className="h-[14px] w-[14px]"><path d="M12 9v4M12 17h.01" /><path d="M10.3 3.9L1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z" /></svg>
                Finish setup to unlock this
              </div>
              <p className="mb-1.5 text-[12px] leading-relaxed text-ink-3">Connect Google Search Console to see real clicks &amp; rankings, not zeros.</p>
              <Link href="/integrations" className="inline-flex items-center gap-1 text-[12.5px] font-semibold text-indigo hover:text-indigo-strong">Connect Search Console<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} className="h-3 w-3"><path d="M5 12h14M13 6l6 6-6 6" /></svg></Link>
            </div>
          )}
        </Panel>
      </div>
    </>
  );
}

function SovRow({ color, lbl, hint, val, valGood }: { color: string; lbl: string; hint: string; val: string; valGood?: boolean }) {
  return (
    <div className="flex items-center gap-2 text-[12.5px]">
      <span className={`h-2 w-2 shrink-0 rounded-full ${color}`} />
      <span className="font-medium text-ink-2">{lbl}</span>
      <span className="text-ink-4">{hint}</span>
      <span className={`ml-auto font-mono font-semibold ${valGood ? "text-good" : "text-ink-2"}`}>{val}</span>
    </div>
  );
}

function Mini({ v, k }: { v: string; k: string }) {
  return (
    <div className="rounded-[11px] border border-line bg-paper px-2 py-2.5 text-center">
      <div className="font-display text-[22px] font-semibold leading-none tracking-[-0.02em] text-ink">{v}</div>
      <div className="mt-1 font-mono text-[10px] uppercase tracking-[0.04em] text-ink-4">{k}</div>
    </div>
  );
}

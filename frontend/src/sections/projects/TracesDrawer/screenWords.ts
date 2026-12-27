import { count as countJs } from "./reader/readerText";
import {
  cap as capJs,
  clock as clockJs,
  dateOf as dateOfJs,
  dayOf as dayOfJs,
  lasted as lastedJs,
  moment as momentJs,
  money as moneyJs,
  WHO as whoJs,
} from "./reader/words";
import type {
  ConversationUnit,
  Exchange,
  Figure,
  Message,
  SessionFacts,
  TopicRow,
  WalkAway,
} from "./screenTypes";

// What the session screen says about a conversation as a whole: its facts,
// the one figure of a turn, and its words as plain text.

export const count = countJs as (
  n: number,
  one: string,
  many?: string,
) => string;
export const cap = capJs as (text: string) => string;
export const clock = clockJs as (date: Date) => string;
export const dayOf = dayOfJs as (date: Date) => string;
export const lasted = lastedJs as (ms: number) => string;
export const moment = momentJs as (date: Date) => string;
export const money = moneyJs as (value: number | null) => string | null;
export const dateOf = dateOfJs as (value: unknown) => Date | null;
const WHO = whoJs as Record<Message["role"], string>;

// What a conversation is counted in, and what its ID is called.
const COUNTED: Record<ConversationUnit, string> = {
  session: "trace",
  run: "",
  call: "turn",
};
const ID_NAME: Record<ConversationUnit, string> = {
  session: "Session ID",
  run: "Trace ID",
  call: "Call ID",
};

/** The line of facts. What was not recorded is left out. */
export function factsLine(
  facts: SessionFacts | null,
  unit: ConversationUnit,
): string[] {
  if (!facts) return [];
  const from = dateOf(facts.startedAt);
  const cost = facts.cost === 0 ? "$0.00" : money(facts.cost);
  return [
    from && `${dayOf(from)}, ${clock(from)}`,
    facts.durationMs && lasted(facts.durationMs),
    facts.traces && COUNTED[unit] && count(facts.traces, COUNTED[unit]),
    cost && (facts.observed ? `${cost} observed` : cost),
    facts.userId,
  ].filter((one): one is string => Boolean(one));
}

/** What the row of a topic's list knows of the conversation as a whole. */
export function factsOfRow(row: TopicRow | null): SessionFacts | null {
  const metrics = row?.diagnosis?.metrics;
  if (!row || !metrics) return null;
  return {
    startedAt: row.started_at ?? null,
    durationMs: metrics.duration_ms ?? null,
    traces: metrics.turns ?? null,
    cost: metrics.cost_usd ?? null,
    tokens: metrics.tokens ?? null,
    userId: row.user_id || null,
  };
}

const AWAY: Record<WalkAway, string> = {
  "": "",
  left: "No longer in this topic",
  badly: "Not in the part you chose",
  past: "Not among the newest 5,000",
  range: "Not in this time range",
};
/** Why a conversation has no place in the list, in words (`walk.away`). */
export const awayWords = (away?: WalkAway): string => AWAY[away ?? ""] ?? "";

// Every digit that was recorded, without the noise of adding floats, and
// whole cents.
const exactCost = (cost: number) => {
  const digits = cost.toLocaleString("en-US", {
    useGrouping: false,
    maximumSignificantDigits: 12,
  });
  const cents = digits.split(".")[1]?.length ?? 0;
  return `$${cents < 2 ? cost.toFixed(2) : digits}`;
};

export interface Detail {
  label: string;
  value: string;
  /** What a click copies, where that is not what stands there. */
  copy?: string;
  /** The way to more of it, and what it is called. */
  to?: string;
  toName?: string;
}

/** The same facts spelled out, and the ones the line has no room for. */
export function detailsOf(
  facts: SessionFacts | null,
  {
    unit,
    id,
    more = [],
    userLink,
  }: {
    unit: ConversationUnit;
    id: string;
    more?: Detail[];
    userLink?: string;
  },
): Detail[] {
  const from = dateOf(facts?.startedAt);
  const ms = facts?.durationMs;
  const long =
    ms &&
    (ms < 60_000
      ? `${(ms / 1000).toLocaleString("en-US")} s`
      : `${lasted(ms)} (${Math.round(ms / 1000).toLocaleString("en-US")} s)`);
  const rows: (Detail | false | "" | 0 | null | undefined)[] = [
    from && { label: "Started", value: moment(from), copy: from.toISOString() },
    long && { label: "Duration", value: long, copy: String(ms / 1000) },
    facts?.traces &&
      COUNTED[unit] && {
        label: `${cap(COUNTED[unit])}s`,
        value: String(facts.traces),
      },
    // Seen requests of which none said its cost: that is not 0.
    facts &&
      (facts.cost !== null || facts.observed) && {
        label: facts.observed ? "Observed cost" : "Cost",
        value: facts.cost === null ? "Unknown" : exactCost(facts.cost),
        copy: facts.cost === null ? undefined : String(facts.cost),
      },
    facts?.tokens && {
      label: "Tokens",
      value: facts.tokens.toLocaleString("en-US"),
      copy: String(facts.tokens),
    },
    facts?.userId && {
      label: "User",
      value: facts.userId,
      to: userLink,
      toName: "Open this user in Users",
    },
    ...more,
    { label: ID_NAME[unit], value: id },
  ];
  return rows.filter((row): row is Detail => Boolean(row));
}

// ---- The one figure at the end of a line of the turns ----

export const FIGURES: Record<Figure, string> = {
  duration: "Duration",
  cost: "Cost",
  tokens: "Tokens",
};
const VALUE: Record<Figure, (turn: Exchange) => number | null> = {
  duration: (turn) => turn.latencyMs,
  cost: (turn) => turn.cost,
  tokens: (turn) => turn.tokens,
};

/** The figure the lines show: the one this person chose, else the first that
 * was recorded; null where none was. */
export function figureOf(
  turns: Exchange[],
  chosen: Figure | null,
): Figure | null {
  const recorded = (Object.keys(FIGURES) as Figure[]).filter((figure) =>
    turns.some((turn) => (VALUE[figure](turn) ?? 0) > 0),
  );
  if (chosen && recorded.includes(chosen)) return chosen;
  return recorded[0] ?? null;
}

/** The conversation as plain text, whole, whatever is folded. */
export const asPlainText = (turns: Exchange[]): string =>
  turns
    .flatMap((turn) => turn.messages)
    .filter((message) => message.text.trim())
    .map((message) => `${WHO[message.role]}: ${message.text}`)
    .join("\n\n");

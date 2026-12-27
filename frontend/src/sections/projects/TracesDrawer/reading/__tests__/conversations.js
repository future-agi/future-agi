import { readingOf } from "../../useSessionReading";
import { exchangesOf } from "../../useUnitWords";

// Conversations for the tests of the session screen and its reading, as the
// transcript endpoint sends them. Every word in them is made up for these
// tests.

const AT = Date.parse("2026-12-20T09:00:00Z");

/** Such an answer in the shapes the parts of the screen share. */
export const talkOf = (data, lens = "want") => ({
  exchanges: exchangesOf(data),
  reading: readingOf(data, lens),
});

/** One message. */
export const said = (turn, role, text, extra = {}) => ({
  role,
  text,
  turn,
  tool: null,
  broke: false,
  omitted_before: 0,
  steps_unlisted: false,
  read: "whole",
  cut: null,
  ...extra,
});

/** A tool call the agent made. */
export const called = (turn, name, input, result, extra = {}) => {
  const { error = "", kind = "tool", step_kind: step = "" } = extra;
  return said(turn, "tool", `${name} ${input} -> ${error || result}`, {
    tool: {
      name,
      status: error ? "error" : "ok",
      kind,
      step_kind: step,
      input,
      result,
      error,
    },
  });
};

/** What a reading found. */
export const found = (extra = {}) => ({
  by_model: true,
  failure_present: true,
  title: "Refund claimed too early",
  sentence: "The agent said the refund was done while it was still pending",
  mode: "claimed an action that did not happen",
  wanted: "The user wanted the agent to refund a double charge",
  wanted_label: "Refund a double charge",
  did: "Said that the refund was done",
  feeling: "frustrated",
  feeling_words: "Frustrated by the wait",
  signals: ["reasked", "corrected"],
  quotes: [{ text: "Your refund is done.", turn: 1 }],
  broke_turn: 1,
  read_at: "2026-12-21T00:00:00Z",
  metrics: {
    turns: 2,
    duration_ms: 19 * 60000,
    tokens: 900,
    cost_usd: 0.0021,
    error_count: 0,
  },
  evals: [],
  ...extra,
});

/** The endpoint's answer for these messages, a minute apart. */
export function answer(messages, extra = {}) {
  const turns = messages.map((message, index) => ({ ...message, index }));
  const numbers = [...new Set(turns.map((message) => message.turn))];
  return {
    unit_id: "8f3a51c2-0000-4000-8000-000000000001",
    unit: "sessions",
    unit_label: { one: "session", many: "sessions" },
    started_at: new Date(AT).toISOString(),
    outcome: "unresolved",
    topic: { id: "t1", name: "Refund status", lens: "want" },
    summary: "Asked where a refund is",
    chips: [
      { key: "prompt_version", label: "Prompt version", value: "v2.4" },
      { key: "plan", label: "Plan", value: "free" },
    ],
    timeline: [],
    turns,
    links: { session_url: "/dashboard/observe/p1/s", trace_url: null },
    text_missing: false,
    content_unavailable: false,
    reading: null,
    diagnosis: found(),
    exchanges: numbers.map((turn) => ({
      turn,
      started_at: new Date(AT + (turn - 1) * 60000).toISOString(),
      latency_ms: 1200,
      trace_id: `t-${turn}`,
      trace_url: `/dashboard/observe/p1/trace/t-${turn}`,
    })),
    ...extra,
  };
}

/** Two turns: it broke in the first, and the user came back. */
export const refund = (extra) =>
  answer(
    [
      said(1, "user", "I was charged twice, please refund one."),
      called(1, "refund.create", '{"order": 7}', '{"status": "pending"}'),
      said(1, "agent", "Good news! Your refund is done. Anything else?", {
        broke: true,
      }),
      said(2, "user", "It is not on my card. Is it really done?"),
      said(2, "agent", "Yes, it is done."),
    ],
    extra,
  );

/** A conversation of `n` turns that broke in turn `at`. */
export const long = (n, at, extra) =>
  answer(
    Array.from({ length: n }, (_, k) => [
      said(k + 1, "user", `Question ${k + 1} about my order`),
      said(
        k + 1,
        "agent",
        `Answer ${k + 1}. ${"It goes on with more words than one line. ".repeat(6)}`,
        { broke: k + 1 === at },
      ),
    ]).flat(),
    {
      diagnosis: found({
        broke_turn: at,
        quotes: [{ text: `Answer ${at}.`, turn: at }],
        metrics: { ...found().metrics, turns: n },
      }),
      ...extra,
    },
  );

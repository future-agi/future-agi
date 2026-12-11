// The behaviour part of a saved explanation, shaped as the behaviour stage
// keeps it: `{ event_id, summary: { a, b, rows, path, traces, reason, flips,
// example_pair, pairs_reason }, reason }`. FLIPS and EXAMPLE_PAIR are the
// older top-level shape the page still reads; STAGE_FLIPS and
// STAGE_EXAMPLE_PAIR are the matched pairs as the stage writes them.

import { PROMPT_EVENT } from "./whyFixtures";

const step = (name, ghost = false) => ({ name, ghost });

// The runs with Prompt v2.4 stop calling the reminder tool: its row has the
// largest standardised change, and the path with v2.4 shows it as a ghost.
export const ROWS = [
  {
    key: "tool:reminder.create",
    label: "reminder.create",
    a: 0.92,
    b: 0.04,
    unit: "per run",
    change: -3.1,
  },
  {
    key: "llm_calls",
    label: "LLM calls",
    a: 3.4,
    b: 2.6,
    unit: "per run",
    change: -0.9,
  },
  {
    key: "output_tokens",
    label: "Tokens per call",
    a: 182,
    b: 121,
    unit: "tokens",
    change: -0.7,
  },
  {
    key: "spans",
    label: "Spans",
    a: 9.1,
    b: 8.2,
    unit: "per run",
    change: -0.4,
  },
  {
    key: "errored_runs",
    label: "Runs with errors",
    a: 2.1,
    b: 2.3,
    unit: "%",
    change: 0.05,
  },
];

export const PATH = {
  a: {
    share: 0.64,
    truncated: false,
    steps: [
      step("order.lookup"),
      step("refund.create"),
      step("reminder.create"),
      step("reply"),
    ],
  },
  b: {
    share: 0.71,
    truncated: false,
    steps: [
      step("order.lookup"),
      step("refund.create"),
      step("reminder.create", true),
      step("reply"),
    ],
  },
};

export function behaviour({ summary = {}, ...rest } = {}) {
  return {
    event_id: PROMPT_EVENT,
    reason: null,
    ...rest,
    summary: {
      a: { label: "Other versions" },
      b: { label: "Prompt v2.4" },
      rows: ROWS,
      path: PATH,
      traces: { a: 310, b: 1200 },
      reason: null,
      ...summary,
    },
  };
}

// Eight steps a side, as long as the stage keeps them, each two words: the
// rows and this path together pass the word cap.
export const LONG_PATH = {
  a: {
    share: 0.3,
    truncated: true,
    steps: Array.from({ length: 8 }, (_, i) => step(`plan step${i}`)),
  },
  b: {
    share: 0.25,
    truncated: true,
    steps: Array.from({ length: 8 }, (_, i) => step(`act step${i}`)),
  },
};

export const FLIPS = {
  worse: 61,
  better: 4,
  same: 135,
  matched_on: "same kind of request, same tool reply",
};

export const EXAMPLE_PAIR = {
  before: {
    label: "Other versions · resolved",
    turns: [
      { role: "user", text: "Where is my refund?" },
      { role: "tool", text: "pending_settlement" },
      {
        role: "assistant",
        text: "It is pending and settles in 2 days.",
        differs: true,
      },
    ],
  },
  after: {
    label: "Prompt v2.4 · not resolved",
    turns: [
      { role: "user", text: "Where is my refund?" },
      { role: "tool", text: "pending_settlement" },
      { role: "assistant", text: "Done, I've refunded you.", differs: true },
    ],
  },
};

export const BEFORE_TRACE = "7b0c1e52-4a8f-4d2b-9c61-0e3f5a1d2b47";
export const AFTER_TRACE = "c3d9a0f4-1e6b-4f7a-8d25-6b4e2f9a0c18";

export const STAGE_FLIPS = {
  worse: 31,
  better: 4,
  same: 165,
  matched_on: "same day, service, entry span and first tool",
};

// The first pair that went worse: only the run with Prompt v2.4 errored.
export const STAGE_EXAMPLE_PAIR = {
  before: {
    label: "Other versions · no error",
    trace_id: BEFORE_TRACE,
    turns: [
      { role: "user", text: "Can I move my booking?", differs: false },
      { role: "tool", text: "slot_available", differs: false },
      {
        role: "assistant",
        text: "Yes, it is moved to Friday.",
        differs: true,
      },
    ],
  },
  after: {
    label: "Prompt v2.4 · error",
    trace_id: AFTER_TRACE,
    turns: [
      { role: "user", text: "I need to move my booking", differs: false },
      { role: "tool", text: "slot_available", differs: false },
      {
        role: "assistant",
        text: "Sorry, I can't change bookings.",
        differs: true,
      },
    ],
  },
};

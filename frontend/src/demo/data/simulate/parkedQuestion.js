/* The builder asked something, nobody answered, and the question was parked.
   Opening the environment again shows the same question, not a new design. */
import { DAY, HOUR, ago, nowIso, uid } from "../../ids";

const QUESTION = uid("hotel:question");
let answered = null;

const text = (sequence, role, kind, content, at, payload = {}) => ({
  message_id: sequence === 3 ? QUESTION : uid(`hotel:message:${sequence}`),
  sequence,
  role,
  kind,
  state: "completed",
  stage: "awaiting_user_input",
  content,
  payload,
  created_at: at,
});

const OPTIONS = [
  {
    value: "charge",
    label: "Charge the first night",
    description: "Late cancellations cost one night.",
  },
  {
    value: "free",
    label: "Let them cancel free",
    description: "No fee at any time.",
  },
];
const PROMPT =
  "The code and the policy page disagree about late cancellations. Which one should the scenarios test?";

export const answerParkedQuestion = (env, value) => {
  answered = { value, at: nowIso() };
  env.status = "building";
  env.stage = "generating_scenarios";
  env.updatedAt = answered.at;
};

export const hotelConversation = (env) => ({
  conversation_id: uid("hotel:conversation"),
  job_id: env.id,
  state: answered ? "running" : "waiting_for_user",
  stage: env.stage,
  active_invocation_id: null,
  blocking_input: answered
    ? null
    : {
        schema_version: 1,
        source: "chat",
        message_id: QUESTION,
        kind: "question",
        question_id: QUESTION,
        prompt: PROMPT,
        options: OPTIONS,
        multi: false,
        options_only: false,
        warm_until: ago(18 * HOUR),
        parked: true,
        expires_at: ago(-13 * DAY),
      },
  messages: [
    text(
      1,
      "assistant",
      "message",
      "I've read the booking desk code. It has 6 tools and 11 rules.",
      ago(2 * DAY),
    ),
    text(
      2,
      "assistant",
      "message",
      "I've designed the environment: rooms, rates, guests and bookings.",
      ago(2 * DAY - HOUR),
    ),
    text(3, "assistant", "question", PROMPT, ago(19 * HOUR), {
      options: OPTIONS,
    }),
    ...(answered
      ? [
          text(
            4,
            "user",
            "message",
            OPTIONS.find((one) => one.value === answered.value)?.label ??
              answered.value,
            answered.at,
          ),
          text(
            5,
            "assistant",
            "message",
            "Thanks. I'm carrying on from the same design and writing the scenarios.",
            answered.at,
          ),
        ]
      : []),
  ],
  events: [],
  event_watermark: 0,
  history: { messages: { oldest_sequence: 1, has_older: false } },
  events_has_newer: false,
  runtime: {
    state: answered ? "ready" : "parked",
    warm_until: null,
    degraded: false,
    available: true,
  },
});

import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { errorStatus } from "src/sections/projects/requestErrors";
import { ACTION } from "./whyApi";

// The replay that splits changes that landed together: the same
// conversations run in Simulate with each change alone. The page asks the
// server for it; until Simulate can play back recorded tool replies, the
// server answers 409 `replay_unavailable` with what the replay would take,
// and the button says so instead of starting anything.

const isText = (value) => typeof value === "string" && value.trim() !== "";
const isCount = (value) => Number.isInteger(value) && value >= 0;

/** Conversations the replay runs on each side, as the server's default. */
export const REPLAY_SAMPLE = 200;

const REFUSED = "replay_unavailable";

/**
 * "Test each change", for changes that landed together: the replay is
 * what splits them, so it is the verdict's one action. Null for any other
 * verdict.
 */
export function replayAction(result) {
  if (result?.verdict?.kind !== "overlap") return null;
  return {
    id: ACTION.REPLAY,
    label: "Test each change",
    tip: "Replays the same conversations in Simulate with each change alone",
  };
}

/**
 * Asks the server to replay the explanation's conversations. Resolves to
 * `{ started: result }` once a replay starts, or `{ refused: { message,
 * estimate } }` when the server cannot replay yet (409
 * `replay_unavailable`). Any other failure rejects.
 */
export async function requestReplay(explanationId) {
  try {
    const response = await axios.post(apiPath("/tracer/why/replay/"), {
      explanation_id: explanationId,
      sample: REPLAY_SAMPLE,
    });
    return { started: response?.data?.result ?? null };
  } catch (err) {
    const body = err?.response?.data ?? err;
    if (errorStatus(err) === 409 && body?.code === REFUSED) {
      return {
        refused: {
          message: isText(body?.result?.message)
            ? body.result.message.trim()
            : "",
          estimate: body?.result?.estimate ?? null,
        },
      };
    }
    throw err;
  }
}

/**
 * The refusal as the button's tooltip: the server's reason, then what the
 * replay would take, "Replays need Simulate to play back recorded tool
 * replies. · 200 conversations · about 3 min · 40 credits".
 */
export function replayRefusalText(refused, sample = REPLAY_SAMPLE) {
  const minutes = refused?.estimate?.minutes;
  const credits = refused?.estimate?.credits;
  const cost = isCount(minutes) && isCount(credits);
  return [
    isText(refused?.message) ? refused.message : "Replay isn't available yet.",
    cost ? `${sample.toLocaleString()} conversations` : "",
    cost ? `about ${minutes} min` : "",
    cost ? `${credits.toLocaleString()} credits` : "",
  ]
    .filter(Boolean)
    .join(" · ");
}

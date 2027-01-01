import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { errorStatus } from "src/sections/projects/requestErrors";
import { creditsAsUsd } from "src/sections/topics/explore/live/creditUnit";
import { ACTION } from "./whyApi";

// The replay that splits changes that landed together: the same
// conversations run in Simulate with each change alone. Until Simulate can
// play back recorded tool replies the server refuses every one (409
// `replay_unavailable`), so the page does not offer it: a button that can
// only fail helps nobody. The rest is ready for when it can.

const isText = (value) => typeof value === "string" && value.trim() !== "";
const isCount = (value) => Number.isInteger(value) && value >= 0;

/** Conversations the replay runs on each side, as the server's default. */
export const REPLAY_SAMPLE = 200;

const REFUSED = "replay_unavailable";

/** Whether Simulate can replay recorded conversations. Turn it on together
 * with the server, once POST /tracer/why/replay/ starts one. */
export const REPLAY_BUILT = false;

/**
 * "Test each change", for changes that landed together: the replay is
 * what splits them, so it is the verdict's one action. Null for any other
 * verdict, and for all of them until the replay is `built`.
 */
export function replayAction(result, { built = REPLAY_BUILT } = {}) {
  if (!built || result?.verdict?.kind !== "overlap") return null;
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
 * replies. · 200 conversations · about 3 min · $0.40".
 */
export function replayRefusalText(refused, sample = REPLAY_SAMPLE) {
  const minutes = refused?.estimate?.minutes;
  const credits = refused?.estimate?.credits;
  const cost = isCount(minutes) && isCount(credits);
  return [
    isText(refused?.message) ? refused.message : "Replay isn't available yet.",
    cost ? `${sample.toLocaleString()} conversations` : "",
    cost ? `about ${minutes} min` : "",
    cost ? creditsAsUsd(credits) : "",
  ]
    .filter(Boolean)
    .join(" · ");
}

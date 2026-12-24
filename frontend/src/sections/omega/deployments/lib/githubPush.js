import {
  PAUSED_LABEL,
  STOPPED_LABEL,
  absoluteTime,
  relativeTime,
} from "./format";
import { holdOf } from "./holdState";

const REASONS = {
  github_rate_limited: "GitHub is limiting requests",
  github_unreachable: "GitHub could not be reached",
  server_busy: "the server was busy",
  server_error: "the server had a problem of its own",
  deployment_stopped: "the deployment did not take new versions",
  failed: "the last try failed",
};

/**
 * What the page says about a pushed commit that is not live, or null when there
 * is nothing to say: no such push, or a state or reason this page does not know
 * (an older or newer server).
 */
export function pushNoticeOf(push, deployment, now = Date.now()) {
  if (!push) return null;
  const commit = /^[0-9a-f]{40}$/.test(push.commit || "")
    ? `Commit ${push.commit.slice(0, 7)}`
    : "The newest push";
  const hold = holdOf(deployment);
  const held = hold
    ? hold.kind === "stopped"
      ? STOPPED_LABEL.toLowerCase()
      : PAUSED_LABEL.toLowerCase()
    : null;
  const overtaken = push.reason === "overtaken";
  if (!overtaken && !Object.hasOwn(REASONS, push.reason ?? "")) return null;

  if (push.state === "trying") {
    return {
      text: `${commit} is not live yet. It is being tried now.`,
      trying: true,
    };
  }
  if (push.state === "waiting") {
    if (held || push.reason === "deployment_stopped") {
      return {
        text: `${commit} is not live yet: the deployment is ${held || "not running"}. It goes live by itself once the deployment runs again.`,
        held: true,
      };
    }
    const due = Date.parse(push.nextTryAt ?? "");
    const when = !Number.isFinite(due)
      ? "It is tried again by itself."
      : due <= now
        ? "The next try is due now."
        : `Next try at ${absoluteTime(push.nextTryAt)} (${relativeTime(push.nextTryAt, now)}).`;
    return {
      text: `${commit} is not live yet: ${REASONS[push.reason]}. ${when}`,
      due: Number.isFinite(due) ? due : null,
      canTry: true,
    };
  }
  if (push.state !== "given_up") return null;
  const ended = overtaken
    ? `${commit} was not put live: another version was put live while it waited, and that one was kept.`
    : `${commit} did not go live: ${REASONS[push.reason]}.`;
  return held
    ? {
        text: `${ended} The deployment is ${held}: once it runs again, press Try now.`,
        held: true,
      }
    : {
        text: `${ended} ${overtaken ? "Press Try now to put it live after all, or push again." : "It is not tried again by itself."}`,
        canTry: true,
        ended: true,
      };
}

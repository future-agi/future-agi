import { replayIntegration } from "@sentry-internal/replay";
import { filterReplayRecordingEvent } from "./saml-telemetry-urls";
import {
  INSIGHTS_REPLAY_BLOCK_SELECTOR,
  scrubInsightsRecordingEvent,
} from "./insights-telemetry";
import { dropOnExcludedPage } from "./sentry-replay-routes";
import { scrubReplayLinkEvent } from "./replay-link-events";
import {
  SENTRY_REPLAY_BLOCK_SELECTORS,
  sentryBeforeAddRecordingEvent,
} from "../sections/omega/embed/telemetry/sdk-guards";
import { isSensitiveReplayPath } from "./sessionReplayPolicy";

// Attributes Replay records with every character but spaces replaced by "*".
// Replay applies this list only with maskAllText. The recorder writes src,
// href and the other URL-valued attributes (srcset, xlink:href, style) as
// written, made absolute, without consulting this list, so an element whose
// link must not be recorded is blocked instead (replay-block.js). "href" and
// "src" stay listed for the values the recorder does pass through, such as
// an SVG <use href="#id"> reference.
export const REPLAY_MASK_ATTRIBUTES = [
  "title",
  "placeholder",
  "aria-label",
  "href",
  "src",
  "action",
  "formaction",
  "cite",
  "longdesc",
  "poster",
  "ping",
];

// Keep Replay behind its own import boundary, separate from startup monitoring.
export function createSentryReplay() {
  return replayIntegration({
    // Meta events bypass beforeAddRecordingEvent in Sentry 9.28.1. Keep the
    // envelope readable for the fail-closed transport scrubber in main.jsx.
    useCompression: false,
    maskAllText: true,
    blockAllMedia: true,
    maskAttributes: REPLAY_MASK_ATTRIBUTES,
    // Insights page roots and their portals carry this attribute, as do
    // elements that show a one-time or personal link (replay-block.js).
    // Block both Omega-embedded frames and Insights page roots/portals.
    block: [...SENTRY_REPLAY_BLOCK_SELECTORS, INSIGHTS_REPLAY_BLOCK_SELECTOR],
    // Replay 9.28.1 index.js:6228–6234,6290: null skips buffering a Custom event.
    // rrweb Meta and DOM snapshots do not pass through this hook, so Replay is
    // stopped on Insights and sign-in pages (sentry-replay-routes.js), and a
    // segment that saw one of those pages is dropped whole before it is sent
    // (insights-telemetry.js and saml-telemetry-urls.js event processors);
    // this drops the Custom events made there before Replay stops.
    beforeAddRecordingEvent: (event) => {
      // Custom events passed to this hook while a sensitive route (one that
      // shows a signing secret) is open are dropped, and kept again after SPA
      // navigation away from it. That page's DOM is covered by its
      // data-sentry-block elements, not by this hook.
      if (
        typeof window !== "undefined" &&
        isSensitiveReplayPath(window.location.pathname)
      ) {
        return null;
      }
      if (dropOnExcludedPage(event) === null) return null;
      const kept = filterReplayRecordingEvent(event);
      if (kept === null) return null;
      // Breadcrumb text of elements inside a replay block, and the document
      // address in the Office viewer URL (replay-link-events.js).
      const scrubbed = scrubReplayLinkEvent(kept);
      const insightsScrubbed =
        scrubbed === null ? null : scrubInsightsRecordingEvent(scrubbed);
      return insightsScrubbed
        ? sentryBeforeAddRecordingEvent(insightsScrubbed)
        : null;
    },
  });
}

import { replayIntegration } from "@sentry-internal/replay";
import {
  REPLAY_BLOCK_LINKS_SELECTOR,
  REPLAY_BLOCK_SELECTOR,
} from "./replay-block";
import { scrubSamlRecordingEvent } from "./saml-telemetry-urls";

// Recorded DOM never passes through beforeAddRecordingEvent (Replay applies it
// to custom events only). What keeps credential links out of the recorded DOM:
// - Pages whose URL carries a credential are not recorded at all
//   (isCredentialUrl, replay-route-guard.js): reset, invitation and
//   shared-link pages, sign-in links that return to one, and sign-in
//   landings with a token parameter.
// - Elements that show a credential link on other pages are blocked
//   (REPLAY_BLOCK_PROPS, replay-block.js): Replay records them as empty boxes.
//   Renderers of content the app did not write (Markdown, skill files, linked
//   text, operator links, prompt media) block every link and media element
//   except same-origin app links without a credential, judged on the
//   resolved URL (replayBlockPropsForUrl); the billing page blocks invoice
//   PDF links, and the document preview blocks its viewer frame.
// - Links a library writes from a document (the PDF preview's link layer)
//   are blocked by REPLAY_BLOCK_LINKS_SELECTOR on their container.
// - Resource timing entries (performanceSpan, resource.*) are custom events:
//   scrubSamlRecordingEvent keeps only the origin of every resource URL on
//   another origin and drops the query and fragment of the app's own, so a
//   signed image URL is sent without its signature, wherever it carries it.
// - maskAllText and Replay's input masking hide link text and field values.
//
// The rule for URL-valued attributes: the recorder rewrites src, href,
// xlink:href, srcset, style, object data and table background to absolute
// URLs and records them as written (maskAttributes does not apply to them in
// this Replay version), so an element whose href, src or srcset can hold a
// URL from content is blocked (above). Every other attribute goes through
// maskAttributes, which replaces each character of the listed ones: title,
// placeholder and aria-label (the SDK defaults), action and formaction, and
// the URL-valued cite, longdesc, poster and ping. Masking applies with
// maskAllText. "href" and "src" stay listed for the values the recorder
// passes through unchanged, such as an SVG <use href="#id"> reference.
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

// Added to the SDK's own block selectors (".sentry-block",
// "[data-sentry-block]"); listed here so blocking does not depend on them.
const REPLAY_BLOCK_SELECTORS = [
  REPLAY_BLOCK_SELECTOR,
  REPLAY_BLOCK_LINKS_SELECTOR,
];

// Keep Replay behind its own import boundary, separate from startup monitoring.
export function createSentryReplay() {
  return replayIntegration({
    maskAllText: true,
    blockAllMedia: true,
    maskAttributes: REPLAY_MASK_ATTRIBUTES,
    block: REPLAY_BLOCK_SELECTORS,
    beforeAddRecordingEvent: scrubSamlRecordingEvent,
  });
}

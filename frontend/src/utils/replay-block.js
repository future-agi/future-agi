// Elements the app writes that show a one-time or personal link (an
// invitation link, a share link, an invoice link, a document address) are
// recorded by session replay as a blocked box: Sentry Replay and PostHog
// session recording keep only the element's size, not its text, attributes or
// children. Mark only the element that holds the link, never a whole page.
import { REPLAY_BLOCK_CLASS } from "./sessionReplayPolicy";

// Sentry Replay blocks elements with this attribute: it is in the SDK's
// default block list and in the block option in sentry-replay.ts.
export const REPLAY_BLOCK_ATTRIBUTE = "data-sentry-block";
export const REPLAY_BLOCK_SELECTOR = `[${REPLAY_BLOCK_ATTRIBUTE}]`;

/**
 * Props that mark an element as blocked for both recorders: the Sentry
 * attribute and PostHog's block class (REPLAY_BLOCK_CLASS). Spread them onto
 * the element that holds the link; MUI components pass both to their root
 * element. Pass the element's own className so it is kept.
 */
export const replayBlockProps = (className) => ({
  [REPLAY_BLOCK_ATTRIBUTE]: "",
  className: className
    ? `${className} ${REPLAY_BLOCK_CLASS}`
    : REPLAY_BLOCK_CLASS,
});

// PDF.js writes a document's links into the preview's link layer, so no
// component of the app can mark them. Sentry Replay records each link inside
// a container with this attribute as a blocked box, except an in-page "#"
// link (PDF.js writes those for links within the document): sentry-replay.ts
// passes the selector to Replay's block option.
export const REPLAY_BLOCK_LINKS_ATTRIBUTE = "data-replay-block-links";
export const REPLAY_BLOCK_LINKS_SELECTOR = `[${REPLAY_BLOCK_LINKS_ATTRIBUTE}] a[href]:not([href^="#"])`;
export const REPLAY_BLOCK_LINKS_PROPS = Object.freeze({
  [REPLAY_BLOCK_LINKS_ATTRIBUTE]: "",
});

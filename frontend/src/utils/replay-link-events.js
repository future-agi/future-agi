// Text removed from what Sentry sends about link surfaces; nothing is added.
// - withoutViewerSrc drops the document address the Office viewer is loaded
//   with, wherever Sentry sends it: in error events, transactions and spans
//   (beforeSend, beforeSendTransaction and beforeSendSpan in main.jsx) and in
//   Replay's recording events.
// - scrubReplayLinkEvent runs on each Replay custom event (click and key
//   breadcrumbs, performance spans) in beforeAddRecordingEvent
//   (sentry-replay.ts). It applies withoutViewerSrc and drops what an element
//   inside a replay block (replay-block.js) shows in its breadcrumb.
// main.jsx imports this module at startup, so its only import is the replay
// policy module, which imports nothing; Replay itself stays out of it.
import { REPLAY_BLOCK_CLASS } from "./sessionReplayPolicy";

const isObject = (value) =>
  Boolean(value) && typeof value === "object" && !Array.isArray(value);

const isPlainObject = (value) => {
  const proto = Object.getPrototypeOf(value);
  return proto === Object.prototype || proto === null;
};

const escapeRegExp = (value) => value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

// Breadcrumbs of elements inside a replay block.
//
// Replay writes a ui.* breadcrumb's message from the live element and its
// ancestors, outermost first ("div.a > p.b.ph-no-capture[title="…"]"): each
// part is an element's tag, id and classes, then its aria-label, type, name,
// title and alt values, written unescaped (@sentry/core htmlTreeAsString,
// cut at five elements or 200 characters). It copies the recorded node's id,
// class, title, aria-label and a few more attributes into data.node.
//
// The rule: an element is inside a replay block when its own class list, or
// that of an ancestor named before it in the message, holds
// REPLAY_BLOCK_CLASS, which replayBlockProps sets together with Sentry's
// block attribute (that attribute is in neither the message nor the node
// attributes). From the first part with the class, only its tag, id and
// classes are kept, as Replay keeps only the tag and class of a blocked
// element, and the parts naming elements inside it are dropped. Such a node
// keeps only its class, and no text.
//
// Limits: an element blocked by the attribute alone (Insights page roots,
// whose events insights-telemetry.js reduces on Insights pages) is not
// recognised, and neither is a click deep inside a block when Replay cut the
// message before it reached the blocked element. Text in an attribute value
// that reads like the class can only make more of the message go.
const BLOCK_CLASS_IN_MESSAGE = new RegExp(
  `\\.${escapeRegExp(REPLAY_BLOCK_CLASS)}(?=[.[\\s]|$)`,
);
// Further classes after the block class, up to the first attribute or the
// next element.
const MORE_CLASSES = /^[^\s"[]*/;

const hasBlockClass = (value) =>
  typeof value === "string" && value.split(/\s+/).includes(REPLAY_BLOCK_CLASS);

/**
 * A ui.* breadcrumb message cut after the tag, id and classes of the first
 * element inside a replay block; null when it names no such element.
 */
export function blockedBreadcrumbMessage(message) {
  if (typeof message !== "string") return null;
  const match = BLOCK_CLASS_IN_MESSAGE.exec(message);
  if (!match) return null;
  const end = match.index + match[0].length;
  return message.slice(0, end) + message.slice(end).match(MORE_CLASSES)[0];
}

function scrubBlockedBreadcrumb(payload) {
  if (
    typeof payload.category !== "string" ||
    !payload.category.startsWith("ui.")
  ) {
    return payload;
  }
  const message = blockedBreadcrumbMessage(payload.message);
  const node = isObject(payload.data) ? payload.data.node : undefined;
  const attributes = isObject(node) ? node.attributes : undefined;
  const nodeBlocked = isObject(attributes) && hasBlockClass(attributes.class);
  if (message === null && !nodeBlocked) return payload;
  const result = { ...payload };
  if (message !== null) result.message = message;
  if (isObject(node)) {
    const kept =
      isObject(attributes) && typeof attributes.class === "string"
        ? { class: attributes.class }
        : {};
    result.data = {
      ...payload.data,
      node: { ...node, attributes: kept, textContent: "" },
    };
  }
  return result;
}

// The Office viewer the document preview embeds for Word files
// (PdfPreviewDrawer.jsx) is loaded with the document's own address in its
// src parameter, and loading the frame makes a resource span. Wherever a
// string Sentry sends holds the viewer URL, its origin and path stay and its
// query and fragment become `?src=` and this marker, whether the document
// address is signed or not. It is the marker saml-telemetry-urls.js (FILTERED)
// writes for a filtered sign-in URL, so both read the same in Sentry.
export const FILTERED_URL_MARKER = "[Filtered protocol URL]";
// The viewer URL and its query and fragment, which end at whitespace (the
// src value is percent-encoded). A query that already reads `src=` and the
// marker is matched whole, so a second pass changes nothing.
const OFFICE_VIEWER_URL = new RegExp(
  "((?:https?:)?//view\\.officeapps\\.live\\.com/op/embed\\.aspx)" +
    `[?#](?:src=${escapeRegExp(FILTERED_URL_MARKER)}|\\S*)`,
  "gi",
);
// The SDK normalizes events, spans and Replay events (logged values
// included) to a few levels before these hooks see them.
const MAX_DEPTH = 10;

function filterViewerSrc(value, depth) {
  if (typeof value === "string") {
    return value.replace(
      OFFICE_VIEWER_URL,
      (_url, viewer) => `${viewer}?src=${FILTERED_URL_MARKER}`,
    );
  }
  if (!value || typeof value !== "object" || depth >= MAX_DEPTH) return value;
  if (Array.isArray(value)) {
    const items = value.map((item) => filterViewerSrc(item, depth + 1));
    return items.some((item, index) => item !== value[index]) ? items : value;
  }
  if (!isPlainObject(value)) return value;
  let result = value;
  for (const [key, item] of Object.entries(value)) {
    const scrubbed = filterViewerSrc(item, depth + 1);
    if (scrubbed !== item) {
      if (result === value) result = { ...value };
      result[key] = scrubbed;
    }
  }
  return result;
}

/**
 * The value with the Office viewer's src filtered, as above, in every string
 * it holds: the same value when none holds the viewer URL, otherwise a copy.
 * For the SDK's own JSON (events, spans, Replay events): strings, plain
 * objects and arrays; other values are kept as they are. Breadcrumbs are
 * filtered inside the events and Replay events that carry them rather than
 * when they are recorded, since a recorded breadcrumb can still hold values
 * exactly as the app logged them.
 */
export function withoutViewerSrc(value) {
  return filterViewerSrc(value, 0);
}

/**
 * Replay's beforeAddRecordingEvent step for custom events (breadcrumbs and
 * performance spans): the same event when nothing is removed, a copy without
 * the text above, or null (the event is not recorded) if it cannot be read.
 */
export function scrubReplayLinkEvent(event) {
  if (
    !isObject(event) ||
    event.type !== 5 ||
    !isObject(event.data) ||
    !isObject(event.data.payload)
  ) {
    return event;
  }
  try {
    let payload = withoutViewerSrc(event.data.payload);
    if (event.data.tag === "breadcrumb") {
      payload = scrubBlockedBreadcrumb(payload);
    }
    return payload === event.data.payload
      ? event
      : { ...event, data: { ...event.data, payload } };
  } catch {
    return null;
  }
}

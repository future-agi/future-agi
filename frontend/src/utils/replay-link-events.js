// Text removed from what Sentry sends about link surfaces; nothing is added.
// - withoutDocumentAddresses drops the address of a previewed document (as
//   the Office viewer's src, and wherever a recorded previewed address
//   appears) from error events, transactions and spans (beforeSend,
//   beforeSendTransaction and beforeSendSpan in main.jsx) and from Replay's
//   recording events.
// - scrubBlockedUiBreadcrumb (beforeBreadcrumb in main.jsx) and
//   scrubReplayLinkEvent (Replay's beforeAddRecordingEvent, sentry-replay.ts)
//   drop what an element inside a replay block (replay-block.js) shows in a
//   click or key breadcrumb. scrubReplayLinkEvent also applies
//   withoutDocumentAddresses.
// main.jsx loads this module at startup, so its one dependency is the replay
// policy module, which has none; Replay itself stays out of it.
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
// Sentry writes a ui.* breadcrumb's message from the live element and its
// ancestors, outermost first ("div.a > p.b.ph-no-capture[title="…"]"): each
// part is an element's tag, id and classes, then its aria-label, type, name,
// title and alt values, written unescaped (@sentry/core htmlTreeAsString,
// cut at five elements and at 200 characters for Replay, 80 for the core
// breadcrumbs). Replay copies the recorded node's id, class, title,
// aria-label and a few more attributes into data.node.
//
// The rule: an element is inside a replay block when its own class list, or
// that of an ancestor named before it in the message, holds a blocked class:
// REPLAY_BLOCK_CLASS, which replayBlockProps sets together with Sentry's
// block attribute (that attribute is in neither the message nor the node
// attributes), or a class react-pdf and PDF.js give a document page and its
// layers (react-pdf__Page and its react-pdf__Page__* layers, annotationLayer,
// linkAnnotation), which sit inside the page's block (PdfDocumentPreview.jsx)
// and keep a deep link click recognised when the message stops before the
// block itself. From the first part with a blocked class, only its tag, id
// and classes are kept, as Replay keeps only the tag and class of a blocked
// element, and the parts naming elements inside it are dropped. Such a node
// keeps only its class, and no text. The core breadcrumbs also check the
// live element: when it is inside an element with REPLAY_BLOCK_CLASS and the
// message names no blocked class, every part is inside the block, and only
// the outermost part's tag, id and classes are kept.
//
// Limits: an element blocked by the attribute alone (Insights page roots,
// whose events insights-telemetry.js reduces on Insights pages) is not
// recognised. In Replay, a clicked element whose own part fills the 200
// characters leaves no ancestor in the message, so a click inside a block on
// such an element is not recognised. Text in an attribute value that reads
// like a blocked class can only make more of the message go.
const BLOCKED_CLASS_IN_MESSAGE = new RegExp(
  `\\.(?:${escapeRegExp(REPLAY_BLOCK_CLASS)}|react-pdf__Page[\\w-]*|` +
    "annotationLayer|linkAnnotation)(?=[.[\\s]|$)",
);
// Tag, id and classes at the start of a part, up to its first attribute or
// the next element.
const TAG_AND_CLASSES = /^[^\s"[]*/;

const isBlockedClass = (name) =>
  name === REPLAY_BLOCK_CLASS ||
  name.startsWith("react-pdf__Page") ||
  name === "annotationLayer" ||
  name === "linkAnnotation";

const hasBlockedClass = (value) =>
  typeof value === "string" && value.split(/\s+/).some(isBlockedClass);

const isUiBreadcrumb = (breadcrumb) =>
  typeof breadcrumb.category === "string" &&
  breadcrumb.category.startsWith("ui.");

/**
 * A ui.* breadcrumb message cut after the tag, id and classes of the first
 * element inside a replay block; null when it names no such element.
 */
export function blockedBreadcrumbMessage(message) {
  if (typeof message !== "string") return null;
  const match = BLOCKED_CLASS_IN_MESSAGE.exec(message);
  if (!match) return null;
  const end = match.index + match[0].length;
  return message.slice(0, end) + message.slice(end).match(TAG_AND_CLASSES)[0];
}

function scrubBlockedBreadcrumb(payload) {
  if (!isUiBreadcrumb(payload)) return payload;
  const message = blockedBreadcrumbMessage(payload.message);
  const node = isObject(payload.data) ? payload.data.node : undefined;
  const attributes = isObject(node) ? node.attributes : undefined;
  const nodeBlocked = isObject(attributes) && hasBlockedClass(attributes.class);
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

/**
 * beforeBreadcrumb step for the core ui.* breadcrumbs, which reach Sentry
 * inside error events: the message cut as above, judged on the message and
 * on the live element the breadcrumb names (hint.event.target). If the
 * breadcrumb cannot be read, it is kept without its message.
 */
export function scrubBlockedUiBreadcrumb(breadcrumb, hint) {
  if (
    !isObject(breadcrumb) ||
    !isUiBreadcrumb(breadcrumb) ||
    typeof breadcrumb.message !== "string"
  ) {
    return breadcrumb;
  }
  try {
    const cut = blockedBreadcrumbMessage(breadcrumb.message);
    if (cut !== null) return { ...breadcrumb, message: cut };
    const target = hint?.event?.target;
    if (
      typeof target?.closest === "function" &&
      target.closest(`.${REPLAY_BLOCK_CLASS}`)
    ) {
      const outermost = breadcrumb.message.match(TAG_AND_CLASSES)[0];
      return { ...breadcrumb, message: outermost };
    }
    return breadcrumb;
  } catch {
    const { message: _message, ...rest } = breadcrumb;
    return rest;
  }
}

// The marker that replaces a document address. It is the marker
// saml-telemetry-urls.js (FILTERED) writes for a filtered sign-in URL, so
// both read the same in Sentry.
export const FILTERED_URL_MARKER = "[Filtered protocol URL]";

// The Office viewer the document preview embeds for Word files
// (PdfPreviewDrawer.jsx) is loaded with the document's own address in its
// src parameter, and loading the frame makes a resource span. Wherever a
// string Sentry sends holds the viewer URL, its origin and path stay and its
// query and fragment become `?src=` and the marker, whether the document
// address is signed or not. The query and fragment end at whitespace (the
// src value is percent-encoded); one that already reads `src=` and the
// marker is matched whole, so a second pass changes nothing.
const OFFICE_VIEWER_URL = new RegExp(
  "((?:https?:)?//view\\.officeapps\\.live\\.com/op/embed\\.aspx)" +
    `[?#](?:src=${escapeRegExp(FILTERED_URL_MARKER)}|\\S*)`,
  "gi",
);

// Previewed document addresses.
//
// The document preview (PdfPreviewDrawer.jsx) loads a document from its own
// address: pdf.js and the text preview fetch it and the Office viewer is
// loaded with it, so the address can reach network spans, breadcrumbs and
// Replay events. The preview records the address while it is open
// (notePreviewedDocument), and every string Sentry sends then has each
// recorded address replaced by the marker.
//
// A transaction and its spans can be sent after the preview has closed. So
// closing a preview takes its address out of the open set and into a list
// of the last KEEP_CLOSED_PREVIEWS closed previews' addresses, which never
// holds more than that, oldest out first, and lasts for the rest of the page
// load. Set it to 0 to forget an address as soon as its preview closes.
//
// The open set and that list live only in this module's memory and are used
// only to filter: they are never sent, logged, stored or attached to an
// event.
export const KEEP_CLOSED_PREVIEWS = 20;
// The shortest address, and the shortest query or fragment, recorded on its
// own, so that a short value does not replace unrelated text.
const MIN_RECORDED_LENGTH = 8;

const openPreviews = new Map();
const closedPreviews = [];
let recordedAddresses = null;

// Each way an address can be written in what Sentry sends: as written and as
// the browser resolves it (pdf.js fetches the resolved URL), each also
// percent-encoded once; these match unless a letter, digit or one of
// "~+=-_" follows, so a longer value that starts the same way is kept. A
// network span also names the address without its query and fragment, and
// holds the query and the fragment on their own (http.query, http.fragment):
// those parts match only where the value ends (at the end of the text, a
// space, a quote or a closing bracket), so another URL on the same path is
// kept.
function addressForms(address) {
  const whole = new Set([address]);
  const parts = new Set();
  try {
    const url = new URL(address, globalThis.location?.href);
    whole.add(url.href);
    if (/^https?:$/.test(url.protocol) && (url.search || url.hash)) {
      if (url.pathname.length > 1) {
        const bare = `${url.protocol}//${url.host}${url.pathname}`;
        parts.add(bare);
        parts.add(encodeURIComponent(bare));
      }
      parts.add(url.search);
      parts.add(url.hash);
    }
  } catch {
    // An address that does not resolve is matched as written.
  }
  for (const form of [...whole]) whole.add(encodeURIComponent(form));
  return {
    whole: [...whole],
    parts: [...parts].filter((part) => part.length >= MIN_RECORDED_LENGTH),
  };
}

// One pattern for every recorded address, longest forms first, so that a
// whole address is replaced before a part of it.
function recordAddresses() {
  const addresses = new Set([...openPreviews.keys(), ...closedPreviews]);
  const whole = new Set();
  const parts = new Set();
  for (const address of addresses) {
    const forms = addressForms(address);
    forms.whole.forEach((form) => whole.add(form));
    forms.parts.forEach((form) => parts.add(form));
  }
  const alternatives = (forms) =>
    [...forms]
      .sort((a, b) => b.length - a.length)
      .map(escapeRegExp)
      .join("|");
  if (!whole.size) {
    recordedAddresses = null;
    return;
  }
  const wholeForms = `(?:${alternatives(whole)})(?![\\w~+=-])`;
  const partForms = parts.size
    ? `|(?:${alternatives(parts)})(?=$|[\\s"'<>,;)\\]}])`
    : "";
  recordedAddresses = new RegExp(wholeForms + partForms, "g");
}

/**
 * Records the address of a document whose preview has opened. Returns the
 * function to call when the preview closes, or nothing for an address too
 * short to record. Shaped for a React effect.
 */
export function notePreviewedDocument(address) {
  if (typeof address !== "string" || address.length < MIN_RECORDED_LENGTH) {
    return undefined;
  }
  openPreviews.set(address, (openPreviews.get(address) ?? 0) + 1);
  recordAddresses();
  let closed = false;
  return () => {
    if (closed) return;
    closed = true;
    const stillOpen = openPreviews.get(address) - 1;
    if (stillOpen > 0) {
      openPreviews.set(address, stillOpen);
    } else {
      openPreviews.delete(address);
      const index = closedPreviews.indexOf(address);
      if (index >= 0) closedPreviews.splice(index, 1);
      closedPreviews.push(address);
      closedPreviews.splice(
        0,
        Math.max(0, closedPreviews.length - KEEP_CLOSED_PREVIEWS),
      );
    }
    recordAddresses();
  };
}

/** How many closed previews' addresses are kept (a number only, for tests). */
export const closedPreviewCount = () => closedPreviews.length;

const filterText = (text) => {
  const viewer = text.replace(
    OFFICE_VIEWER_URL,
    (_url, viewerUrl) => `${viewerUrl}?src=${FILTERED_URL_MARKER}`,
  );
  return recordedAddresses
    ? viewer.replace(recordedAddresses, FILTERED_URL_MARKER)
    : viewer;
};

// The SDK normalizes events, spans and Replay events (logged values
// included) to a few levels before these hooks see them.
const MAX_DEPTH = 10;

function filterStrings(value, depth) {
  if (typeof value === "string") return filterText(value);
  if (!value || typeof value !== "object" || depth >= MAX_DEPTH) return value;
  if (Array.isArray(value)) {
    const items = value.map((item) => filterStrings(item, depth + 1));
    return items.some((item, index) => item !== value[index]) ? items : value;
  }
  if (!isPlainObject(value)) return value;
  let result = value;
  for (const [key, item] of Object.entries(value)) {
    const scrubbed = filterStrings(item, depth + 1);
    if (scrubbed !== item) {
      if (result === value) result = { ...value };
      result[key] = scrubbed;
    }
  }
  return result;
}

/**
 * The value with the Office viewer's src and every recorded previewed
 * document address replaced by the marker, as above, in every string it
 * holds: the same value when nothing is replaced, otherwise a copy. For the
 * SDK's own JSON (events, spans, Replay events): strings, plain objects and
 * arrays; other values are kept as they are. Breadcrumbs are filtered inside
 * the events and Replay events that carry them rather than when they are
 * recorded, since a recorded breadcrumb can still hold values exactly as the
 * app logged them.
 */
export function withoutDocumentAddresses(value) {
  return filterStrings(value, 0);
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
    let payload = withoutDocumentAddresses(event.data.payload);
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

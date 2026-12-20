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
// recognised. In Replay, a clicked element whose own part takes about 175 or
// more of the 200 characters leaves no room for its parent's part (for a
// PDF link, the 22-character "section.linkAnnotation"), so the message names
// no ancestor, and a click inside a block on such an element is not
// recognised. Text in an attribute value that reads like a blocked class can
// only make more of the message go.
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

// Sentry's htmlTreeAsString appends [title="..."] unescaped (and may
// truncate the message at 80 characters, leaving an unclosed [title="...).
// Strip every [title="..."] attribute segment (closed or truncated) so user
// text in element titles from non-SafeLink components never reaches Sentry
// click/UI breadcrumbs, while keeping tag, id, classes, and other attributes.
const TITLE_ATTR_IN_MESSAGE =
  /\[title="(?:[^"]|"(?!\](?:\[| > |$)))*(?:"\]|$)/g;

export function stripBreadcrumbTitles(message) {
  if (typeof message !== "string" || !message.includes('[title="')) {
    return message;
  }
  return message.replace(TITLE_ATTR_IN_MESSAGE, "");
}

/**
 * beforeBreadcrumb step for the core ui.* breadcrumbs, which reach Sentry
 * inside error events: the message cut as above, judged on the message and
 * on the live element the breadcrumb names (hint.event.target), with element
 * title attributes removed. If the breadcrumb cannot be read, it is kept
 * without its message.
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
    if (cut !== null) {
      return { ...breadcrumb, message: stripBreadcrumbTitles(cut) };
    }
    const target = hint?.event?.target;
    if (
      typeof target?.closest === "function" &&
      target.closest(`.${REPLAY_BLOCK_CLASS}, [data-sentry-block]`)
    ) {
      const outermost = breadcrumb.message.match(TAG_AND_CLASSES)[0];
      return { ...breadcrumb, message: outermost };
    }
    const stripped = stripBreadcrumbTitles(breadcrumb.message);
    if (stripped !== breadcrumb.message) {
      return { ...breadcrumb, message: stripped };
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
// Only http:, https: and blob: addresses of at least MIN_RECORDED_LENGTH
// characters are recorded; a data: URL never is. Each form of an address
// (below) is recorded only from MIN_RECORDED_LENGTH to MAX_FORM_LENGTH
// characters, so a short value does not replace unrelated text, and a very
// long address still has its shorter forms recorded.
const MIN_RECORDED_LENGTH = 8;
const MAX_FORM_LENGTH = 2048;
const RECORDED_PROTOCOLS = new Set(["http:", "https:", "blob:"]);

// The number of open previews of each address, the addresses of the closed
// previews kept (oldest first), and each of those addresses' forms, worked
// out once, when the address was noted.
const openPreviews = new Map();
const closedPreviews = [];
const formsByAddress = new Map();
let recordedAddresses = null;

// The value percent-encoded once, or null when it cannot be (a lone
// surrogate); the other forms of the address are still matched.
const encodedOnce = (value) => {
  try {
    return encodeURIComponent(value);
  } catch {
    return null;
  }
};

// Each way an address can be written in what Sentry sends, resolved against
// the page once, when the address is noted (pdf.js fetches the resolved
// URL); null when the address is not recorded.
// - whole: the address as written and as resolved, each also
//   percent-encoded once. These match unless a letter, digit, "/", "." or
//   one of "~+=-_" follows, and are tried first, so an address sent as it
//   was noted is replaced whole, whatever characters its query holds.
// - bare: an http(s) address without its query and fragment, as written and
//   as resolved (as a network span names it), each also percent-encoded
//   once. It matches with any query or fragment after it, up to the next
//   space (or, encoded, the end of the parameter value), so the address
//   still matches once an earlier filter has removed some of its parameters
//   (a signature, say); but not when the path goes on: a longer path is
//   another document.
// - query: the address's query and its fragment on their own, as http.query
//   and http.fragment hold them, matched only where the value ends (at the
//   end of the text, a space, a quote or a closing bracket).
function addressForms(address) {
  if (typeof address !== "string" || address.length < MIN_RECORDED_LENGTH) {
    return null;
  }
  const url = new URL(address, globalThis.location?.href);
  if (!RECORDED_PROTOCOLS.has(url.protocol)) return null;
  const whole = new Set([address, url.href]);
  const bare = new Set();
  const encodedBare = new Set();
  const query = new Set();
  if (/^https?:$/.test(url.protocol)) {
    if (url.pathname.length > 1) {
      const written = address.split(/[?#]/, 1)[0];
      const resolved = `${url.protocol}//${url.host}${url.pathname}`;
      for (const path of [written, resolved]) {
        bare.add(path);
        encodedBare.add(encodedOnce(path));
      }
    }
    query.add(url.search);
    query.add(url.hash);
  }
  for (const form of [...whole]) whole.add(encodedOnce(form));
  const usable = (forms) =>
    [...forms].filter(
      (form) =>
        form &&
        form.length >= MIN_RECORDED_LENGTH &&
        form.length <= MAX_FORM_LENGTH,
    );
  const found = {
    bare: usable(bare),
    encodedBare: usable(encodedBare),
    query: usable(query),
  };
  // A whole form that is also a bare form (an address with no query or
  // fragment) is left to the bare forms, which also take a query after it.
  found.whole = usable(whole).filter(
    (form) => !found.bare.includes(form) && !found.encodedBare.includes(form),
  );
  return Object.values(found).some((forms) => forms.length) ? found : null;
}

// What may follow each kind of form. A value ends at the end of the text, a
// space, a quote or a closing bracket, and inside a parameter value also at
// "&". A bare form may first take a query or fragment: plain, up to the next
// space; encoded, up to the end of the parameter value (encodeURIComponent
// leaves "'" as it is, so a quote does not end it).
const ENDS = `(?=$|[\\s"'<>,;)\\]}])`;
const ENDS_IN_PARAM = `(?=$|[\\s"'<>,;)\\]}&])`;
const AFTER_WHOLE = "(?![\\w~+=/.-])";
const AFTER_BARE = `(?:[?#]\\S*)?${ENDS}`;
const AFTER_ENCODED_BARE = `(?:(?:%3[Ff]|%23)[^\\s"<>&]*)?${ENDS_IN_PARAM}`;

// One pattern for every recorded address: whole forms first, then bare
// forms, then queries and fragments, the longest form first in each kind.
// Forms of addresses no longer open or kept are forgotten. If the pattern
// cannot be built, the previous one stays in use.
function recordAddresses() {
  try {
    const live = new Set([...openPreviews.keys(), ...closedPreviews]);
    for (const address of [...formsByAddress.keys()]) {
      if (!live.has(address)) formsByAddress.delete(address);
    }
    const forms = { whole: [], bare: [], encodedBare: [], query: [] };
    for (const found of formsByAddress.values()) {
      for (const kind of Object.keys(forms)) forms[kind].push(...found[kind]);
    }
    const group = (kind, after) => {
      if (!forms[kind].length) return [];
      const longestFirst = [...new Set(forms[kind])].sort(
        (a, b) => b.length - a.length,
      );
      return [`(?:${longestFirst.map(escapeRegExp).join("|")})${after}`];
    };
    const pattern = [
      ...group("whole", AFTER_WHOLE),
      ...group("bare", AFTER_BARE),
      ...group("encodedBare", AFTER_ENCODED_BARE),
      ...group("query", ENDS),
    ].join("|");
    recordedAddresses = pattern ? new RegExp(pattern, "g") : null;
  } catch {
    // The previous pattern stays in use.
  }
}

/**
 * Records the address of a document whose preview has opened, with its
 * forms worked out now, against the page as it is. Returns the function to
 * call when the preview closes, or nothing for an address that is not
 * recorded (see above). Shaped for a React effect; never throws.
 */
export function notePreviewedDocument(address) {
  if (!formsByAddress.has(address)) {
    let found = null;
    try {
      found = addressForms(address);
    } catch {
      // An address that does not resolve is not recorded.
    }
    if (!found) return undefined;
    formsByAddress.set(address, found);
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

// Stands for a field, item or value that could not be read or filtered; it
// is left out of the result.
const UNREADABLE = Symbol("unreadable");

// Every string in the value filtered (filterText): the same value when
// nothing changes, otherwise a copy. Walks plain objects and arrays; other
// values are kept as they are. When failClosed is set, an error never lets
// a value through unfiltered: a string that cannot be filtered becomes the
// marker, and a field, item or value that cannot be read or filtered is
// UNREADABLE (left out by its container). Otherwise the error is thrown.
function filterStrings(value, depth, failClosed) {
  try {
    if (typeof value === "string") return filterText(value);
    if (!value || typeof value !== "object" || depth >= MAX_DEPTH) {
      return value;
    }
    const isArray = Array.isArray(value);
    if (!isArray && !isPlainObject(value)) return value;
    // Each field is read once, on its own, so one that cannot be read does
    // not keep the others from being filtered.
    const kept = [];
    let changed = false;
    for (const key of Object.keys(value)) {
      let item;
      let filtered;
      try {
        item = value[key];
        filtered = filterStrings(item, depth + 1, failClosed);
      } catch (error) {
        if (!failClosed) throw error;
        filtered = UNREADABLE;
      }
      if (filtered !== item) changed = true;
      if (filtered !== UNREADABLE) kept.push([key, filtered]);
    }
    if (!changed) return value;
    return isArray ? kept.map(([, item]) => item) : Object.fromEntries(kept);
  } catch (error) {
    if (!failClosed) throw error;
    return typeof value === "string" ? FILTERED_URL_MARKER : UNREADABLE;
  }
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
 *
 * Fails closed and never throws, since beforeSend, beforeSendSpan and
 * beforeSendTransaction must always get an event or span back: a string
 * that cannot be filtered becomes the marker, a field or item that cannot be
 * read or filtered is left out, and a value that cannot be read at all
 * becomes an empty object.
 */
export function withoutDocumentAddresses(value) {
  try {
    const result = filterStrings(value, 0, true);
    return result === UNREADABLE ? {} : result;
  } catch {
    return {};
  }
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
    let payload = filterStrings(event.data.payload, 0, false);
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

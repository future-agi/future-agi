// Shared helpers for the backend's `content_unavailable` field.
//
// Hydrated rows (spans, traces, sessions, queue items, voice rows, shared
// links) list the sides whose full content could not be read. The `input` /
// `output` (or first / last message) text on such a row is only a stored,
// shortened preview, so consumers must never treat it as the full content.
// The field may be absent, null, a non-array or hold unknown side names.

// Known sides and how they read in copy. Its keys define the known sides.
export const CONTENT_UNAVAILABLE_SIDE_LABELS = {
  input: "input",
  output: "output",
  first_message: "first message",
  last_message: "last message",
};

// Chip label on surfaces that show the stored preview.
export const CONTENT_UNAVAILABLE_LABEL =
  "Full content unavailable — preview shown";

// Chip label on surfaces that hide the preview, and the value consumers bind
// in place of anything read from an unavailable side.
export const CONTENT_UNAVAILABLE_VALUE = "Full content unavailable";

const isKnownSide = (side) =>
  typeof side === "string" &&
  Object.prototype.hasOwnProperty.call(CONTENT_UNAVAILABLE_SIDE_LABELS, side);

// The listed sides this UI knows about, in their original order.
export const knownUnavailableSides = (sides) =>
  Array.isArray(sides) ? sides.filter(isKnownSide) : [];

// True when `obj.content_unavailable` lists the known side `side`.
export const isSideUnavailable = (obj, side) =>
  knownUnavailableSides(obj?.content_unavailable).includes(side);

// The listed unavailable side that a dotted key of the same object reads
// (`input`, `input.value`, `output.messages`), else null. `<side>.mime_type`
// is metadata, not content, so it never matches.
export const unavailableSideForKey = (sides, key) => {
  const path = String(key);
  const match = knownUnavailableSides(sides).find(
    (side) =>
      path !== `${side}.mime_type` &&
      (path === side || path.startsWith(`${side}.`)),
  );
  return match ?? null;
};

import { groupByPosition } from "./attachmentPlacement";
import { occurrenceFromUri, uuid } from "./contract";

// The attribute an SDK names its attachment references in. A stored span that
// carries it shows it as plain text; placement never reads it.
const carrier = "fi.attachment.refs";
const uriLike = (s) => typeof s === "string" && /^\s*fi-attachment/i.test(s);

/** JSON-decodes a small string that looks like an array or object. */
function decoded(value) {
  if (
    typeof value !== "string" ||
    value.length > 16384 ||
    !/^\s*(?:\[|{)/.test(value) ||
    new TextEncoder().encode(value).length > 16384
  )
    return value;
  try {
    return JSON.parse(value);
  } catch {
    return value;
  }
}

/**
 * True when an attribute value is attachment plumbing rather than content:
 * the reference carrier itself, an attachment URI (bare, as `{ uri }`, or
 * JSON-encoded), JSON naming an attachment, a bare UUID, or `turn.audio`.
 * The span attribute view prints such values as plain text only.
 */
export function reservedClipValue(path, value) {
  const parsed = decoded(value);
  return (
    path[0] === carrier ||
    uriLike(value) ||
    uriLike(parsed?.uri) ||
    (typeof value === "string" &&
      (/^\s*\{\s*"uri"\s*:/.test(value) ||
        (/^\s*(?:\[|{)/.test(value) && /fi-attachment/i.test(value)) ||
        uuid.safeParse(value).success)) ||
    path.join(".") === "turn.audio"
  );
}

/**
 * Where each projected audio clip of a span plays inline.
 *
 * The clips and their placement come from the span's authorized projection
 * (`items`): only audio it lists can be placed, and never the whole-call
 * recording. Attributes hold content, not placement: a clip plays, at most
 * once, beside the attribute whose value names its occurrence URI. A turn
 * recording no attribute names goes to `fallback`, in the position order the
 * span's attachment list uses; those without a position keep the projection's
 * order. Any other audio stays unplaced and is listed with the span's
 * attachments.
 *
 * Returns `paths` (JSON-encoded attribute path -> clips), `placed` (every
 * occurrence id taken here) and `fallback`.
 */
export function clipPlacement(attributes, items) {
  const audio = new Map(
    items
      .filter(
        (x) =>
          x.reference.modality === "audio" &&
          x.reference.purpose !== "conversation_recording",
      )
      .map((x) => [x.reference.occurrence_id, x]),
  );
  const paths = new Map();
  const placed = new Set();
  function place(path, id) {
    if (!audio.has(id) || placed.has(id)) return;
    const k = JSON.stringify(path);
    paths.set(k, [...(paths.get(k) || []), audio.get(id)]);
    placed.add(id);
  }
  // Bounded walk over the attribute tree: at most 16,000 values, 32 deep.
  let visited = 0;
  function visit(value, path) {
    if (++visited > 16000 || path.length > 32) return;
    const candidate = decoded(value);
    const id = occurrenceFromUri(
      typeof candidate === "string" ? candidate : candidate?.uri,
    );
    if (id) place(path, id);
    else if (value && typeof value === "object")
      for (const [k, v] of Object.entries(value)) visit(v, [...path, k]);
  }
  for (const [key, val] of Object.entries(attributes))
    if (key !== carrier) visit(val, [key]);
  const turns = [...audio.values()].filter(
    ({ reference }) =>
      reference.purpose === "turn_recording" &&
      !placed.has(reference.occurrence_id),
  );
  const fallback = groupByPosition(turns).flatMap((group) => group.items);
  for (const { reference } of fallback) placed.add(reference.occurrence_id);
  return { paths, placed, fallback };
}

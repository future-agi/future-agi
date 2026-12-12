import { occurrenceFromUri, referenceSchema, uuid } from "./contract";

// The span attribute the SDK writes its attachment references into.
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
 * Only audio the span's authorized projection lists can be placed, and never
 * the whole-call recording. A clip is placed, at most once, at:
 *   1. the attribute path whose value names its occurrence URI; else
 *   2. its slot in the reference carrier, when the carrier is a valid list
 *      and that entry matches the projected reference field for field.
 * A turn recording placed nowhere goes to `fallback`. Any other audio with
 * no explicit destination stays unplaced and is listed with the span's
 * attachments.
 *
 * Returns `paths` (JSON-encoded attribute path -> clips), `placed` (every
 * occurrence id taken here), `fallback`, and the carrier refs when valid.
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
  const fallback = [];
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
  // Named URIs win, so they are placed before the carrier is read.
  for (const [key, val] of Object.entries(attributes))
    if (key !== carrier) visit(val, [key]);
  const refs = decoded(attributes[carrier]);
  const encoded = attributes[carrier];
  const validRefs =
    Array.isArray(refs) &&
    refs.length <= 64 &&
    new TextEncoder().encode(
      typeof encoded === "string" ? encoded : JSON.stringify(refs),
    ).length <= 16384 &&
    refs.every((ref) => referenceSchema.safeParse(ref).success) &&
    new Set(refs.map((ref) => ref.occurrence_id)).size === refs.length;
  if (validRefs)
    for (const [i, ref] of refs.entries()) {
      const actual = audio.get(ref.occurrence_id)?.reference;
      if (actual && Object.entries(ref).every(([k, v]) => actual[k] === v))
        place([carrier, String(i)], ref.occurrence_id);
    }
  for (const [id, item] of audio)
    if (!placed.has(id) && item.reference.purpose === "turn_recording") {
      fallback.push(item);
      placed.add(id);
    }
  return { paths, placed, fallback, refs: validRefs ? refs : null };
}

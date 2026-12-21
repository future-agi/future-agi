// Single owner of path enumeration + resolution against a row-detail object.
// Mirrors the BE mapping resolvers (tracer/utils/eval.py): soft-flattened
// span_attributes paths, spans/traces collections addressed by index.

import {
  canonicalEntries,
  canonicalKeys,
  stripAttributePathPrefix,
} from "src/utils/utils";
import {
  knownUnavailableSides,
  unavailableSideForKey,
} from "src/components/traceDetailDrawer/contentUnavailable";
import { isMappingPath } from "./evalMappingPath";

export const EAGER_DEPTH = 5;
export const ARRAY_PEEK = 500;
export const DICT_LIMIT = 5000;

// Subtrees never recursed into — the key stays selectable but its (often
// multi-MB) children are skipped. raw_log is the Vapi call dump;
// metrics_data / call_logs are per-turn payloads; provider_transcript is
// the raw transcript string.
export const NO_RECURSE_KEYS = new Set([
  "raw_log",
  "rawLog",
  "metrics_data",
  "metricsData",
  "call_logs",
  "callLogs",
  "provider_transcript",
  "providerTranscript",
]);

const isObjectLike = (v) => v !== null && typeof v === "object";

// Wrapper keys that stripAttributePathPrefix removes from surfaced paths.
// They must not consume a depth level either — otherwise the visible
// (stripped) path is shorter than the depth budget it was charged.
const FREE_KEYS = new Set(["span_attributes", "spanAttributes"]);

// depthUsed counts NAMED segments only; numeric array indices and stripped
// wrapper keys (FREE_KEYS) ride free.
function walkNode(node, prefix, depthUsed, maxDepth, rawPaths, rawTruncated) {
  if (Array.isArray(node)) {
    node.slice(0, ARRAY_PEEK).forEach((item, idx) => {
      const path = prefix ? `${prefix}.${idx}` : String(idx);
      rawPaths.push(path);
      if (!isObjectLike(item)) return;
      if (depthUsed >= maxDepth) {
        rawTruncated.add(path);
        return;
      }
      walkNode(item, path, depthUsed, maxDepth, rawPaths, rawTruncated);
    });
    return;
  }
  for (const [k, v] of canonicalEntries(node)) {
    if (k.startsWith("_")) continue;
    const path = prefix ? `${prefix}.${k}` : k;
    rawPaths.push(path);
    if (!isObjectLike(v)) continue;
    if (NO_RECURSE_KEYS.has(k)) continue;
    if (!Array.isArray(v) && canonicalKeys(v).length >= DICT_LIMIT) continue;
    const nextDepth = FREE_KEYS.has(k) ? depthUsed : depthUsed + 1;
    if (nextDepth >= maxDepth && !Array.isArray(v)) {
      rawTruncated.add(path);
      continue;
    }
    // Arrays at the boundary still enumerate indices (free); their object
    // items get truncated inside the array branch above.
    walkNode(v, path, nextDepth, maxDepth, rawPaths, rawTruncated);
  }
}

// Soft-flatten (strip span_attributes prefixes) + dedupe, top-level wins.
function flattenAndDedupe(rawPaths, rawTruncated) {
  const seen = new Set();
  const paths = [];
  rawPaths.forEach((p) => {
    const short = stripAttributePathPrefix(p);
    if (seen.has(short)) return;
    seen.add(short);
    paths.push(short);
  });
  const truncated = new Set();
  rawTruncated.forEach((p) => truncated.add(stripAttributePathPrefix(p)));
  return { paths, truncated };
}

export function walkPaths(root, { maxDepth = EAGER_DEPTH } = {}) {
  if (!isObjectLike(root)) return { paths: [], truncated: new Set() };
  const rawPaths = [];
  const rawTruncated = new Set();
  walkNode(root, "", 0, maxDepth, rawPaths, rawTruncated);
  return flattenAndDedupe(rawPaths, rawTruncated);
}

// Walk a dotted path with backtracking. span_attributes bags are flat maps
// whose keys are themselves dotted ("metadata.deep_object"), so a pure
// segment-by-segment descent can never re-find the atomic key walkNode
// enumerated through. Mirror the BE resolver (_resolve_attr): at every
// object node try the longest literal dotted-key join first, backtrack to
// shorter joins, then retry the whole tail inside node.span_attributes.
// Returns { found: boolean, value, unknown: boolean }; a found result also
// carries `side`: the `content_unavailable` side the value was read from,
// else null.
//
// `ownerSides` are the unavailable sides of the object whose span_attributes
// bag `node` is (at the root: extra sides describing the root itself). A
// child object's sides come only from its own marker.
const NOT_FOUND = { found: false, unknown: false };
const UNPARSEABLE_CONTAINER = Symbol("unparseable-json-container");

// Matches Python str.strip() whitespace (JS \s excluding U+FEFF BOM, plus
// ASCII separators \x1c-\x1f and NEL \x85).
// eslint-disable-next-line no-control-regex
const PY_STRIP_EDGE = /^(?:[^\S\uFEFF]|[\x1c-\x1f\x85])+|(?:[^\S\uFEFF]|[\x1c-\x1f\x85])+$/g;

function resolveJsonContainerCandidate(value) {
  if (isObjectLike(value)) return value;
  if (typeof value !== "string") return null;
  const trimmed = value.replace(PY_STRIP_EDGE, "");
  if (!trimmed || (trimmed[0] !== "{" && trimmed[0] !== "[")) return null;
  try {
    const parsed = JSON.parse(trimmed);
    return isObjectLike(parsed) ? parsed : UNPARSEABLE_CONTAINER;
  } catch {
    return UNPARSEABLE_CONTAINER;
  }
}

// Mirror BE _walk_dotted_path on a JSON-parsed span attribute value:
// one own property key or non-negative integer array index per segment,
// no dotted-key joining, no span_attributes descent, and null/undefined
// counts as a miss so _resolve_attr tries the next candidate.
function walkParsedDottedPath(root, segments) {
  let current = root;
  for (const part of segments) {
    if (!isObjectLike(current)) return NOT_FOUND;
    if (Array.isArray(current)) {
      if (!/^\d+$/.test(part)) return NOT_FOUND;
      const idx = Number(part);
      if (idx >= current.length) return NOT_FOUND;
      current = current[idx];
    } else {
      if (!Object.prototype.hasOwnProperty.call(current, part)) {
        return NOT_FOUND;
      }
      current = current[part];
    }
  }
  if (current === null || current === undefined) return NOT_FOUND;
  return { found: true, value: current, unknown: false, side: null };
}

function descendSegments(node, segments, ownerSides = [], inSpanAttrs = false) {
  if (!segments.length) {
    return { found: true, value: node, unknown: false, side: null };
  }
  if (!isObjectLike(node)) return NOT_FOUND;
  if (Array.isArray(node)) {
    const idx = Number(segments[0]);
    if (!Number.isInteger(idx) || idx < 0 || idx >= node.length) {
      return NOT_FOUND;
    }
    return descendSegments(node[idx], segments.slice(1), ownerSides, false);
  }
  // Descending into a collection whose contents were never fetched
  // (session traces beyond the first) is unknowable, not missing.
  if (segments[0] === "spans" && node._spansLoaded === false) {
    return { found: false, unknown: true };
  }
  const entries = Object.fromEntries(canonicalEntries(node));
  const sides = [
    ...ownerSides,
    ...knownUnavailableSides(node.content_unavailable),
  ];
  for (let k = segments.length; k >= 1; k -= 1) {
    const key = segments.slice(0, k).join(".");
    const rest = segments.slice(k);
    if (key in entries) {
      // An explicit span_attributes prefix still reads this node's sides.
      const isAttrBag = FREE_KEYS.has(key);
      const res = descendSegments(
        entries[key],
        rest,
        isAttrBag ? sides : [],
        isAttrBag,
      );
      if (res.found) {
        return { ...res, side: res.side ?? unavailableSideForKey(sides, key) };
      }
      if (res.unknown) return res;
    }
  }
  // Mirror BE _resolve_attr: only inside a span_attributes bag, after literal
  // and dotted walks miss, fall back to JSON-parsing `${prefix}.value` then
  // `prefix` and walking the remaining segments with a plain per-segment walk
  // matching BE _walk_dotted_path (no dotted-key joining, no span_attributes
  // descent, and null treated as a miss so the next candidate is tried).
  if (inSpanAttrs) {
    for (let k = segments.length - 1; k >= 1; k -= 1) {
      const prefix = segments.slice(0, k).join(".");
      const rest = segments.slice(k);
      for (const key of [`${prefix}.value`, prefix]) {
        if (!Object.prototype.hasOwnProperty.call(entries, key)) continue;
        const candidate = resolveJsonContainerCandidate(entries[key]);
        if (candidate === UNPARSEABLE_CONTAINER) return NOT_FOUND;
        if (!candidate) continue;
        const res = walkParsedDottedPath(candidate, rest);
        if (res.found) {
          return {
            ...res,
            side: unavailableSideForKey(sides, key),
          };
        }
      }
    }
  }
  const attrs = entries.span_attributes ?? entries.spanAttributes;
  if (isObjectLike(attrs) && !Array.isArray(attrs) && attrs !== node) {
    return descendSegments(attrs, segments, sides, true);
  }
  return NOT_FOUND;
}

function descend(root, path) {
  return descendSegments(root, path.split("."));
}

export function expandPaths(root, prefixPath, { maxDepth = EAGER_DEPTH } = {}) {
  const target = descend(root, prefixPath);
  if (!target.found || !isObjectLike(target.value)) {
    return { paths: [], truncated: new Set() };
  }
  const rawPaths = [];
  const rawTruncated = new Set();
  walkNode(target.value, prefixPath, 0, maxDepth, rawPaths, rawTruncated);
  return flattenAndDedupe(rawPaths, rawTruncated);
}

export function resolvePath(root, path) {
  if (!isObjectLike(root) || !isMappingPath(path)) return { status: "missing" };
  const result = descend(root, path);
  if (result.found) return { status: "resolved", value: result.value };
  return { status: result.unknown ? "unknown" : "missing" };
}

// The first `content_unavailable` side marked on `value` or on any object
// nested in it, else null. A whole span or collection is stringified with
// every side it holds, so mapping it reads any marked side inside it.
function markedSideWithin(value) {
  if (!isObjectLike(value)) return null;
  if (!Array.isArray(value)) {
    const own = knownUnavailableSides(value.content_unavailable);
    if (own.length) return own[0];
  }
  for (const child of Object.values(value)) {
    const side = markedSideWithin(child);
    if (side) return side;
  }
  return null;
}

// The `content_unavailable` side that the value `path` resolves to in `root`
// was read from, else null. `rootSides` are extra unavailable sides that
// describe the root itself (e.g. a voice call's root span).
export function unavailableSideForPath(root, path, rootSides = []) {
  if (!isObjectLike(root) || !isMappingPath(path)) return null;
  const result = descendSegments(
    root,
    path.split("."),
    knownUnavailableSides(rootSides),
  );
  if (!result.found) return null;
  return result.side ?? markedSideWithin(result.value);
}

// BE parity: _resolve_trace_path orders spans.<n> by (start_time, id) with
// null start_times last. The preview must show spans at the index the BE
// will resolve.
export function sortSpansForMapping(spans) {
  return [...(spans || [])].sort((a, b) => {
    const an = a?.start_time == null;
    const bn = b?.start_time == null;
    if (an !== bn) return an ? 1 : -1;
    if (!an && a.start_time !== b.start_time) {
      return a.start_time < b.start_time ? -1 : 1;
    }
    return String(a?.id) < String(b?.id) ? -1 : 1;
  });
}

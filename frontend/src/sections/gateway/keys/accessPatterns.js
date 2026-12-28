export const MAX_ACCESS_PATTERN_LENGTH = 256;
export const MAX_ACCESS_PATTERN_WILDCARDS = 8;

/**
 * Linear-time glob matcher where '*' matches any run of zero or more chars.
 */
export function matchGlob(pattern, value) {
  let pi = 0;
  let vi = 0;
  let starIdx = -1;
  let matchIdx = 0;
  while (vi < value.length) {
    if (pi < pattern.length && pattern[pi] === value[vi]) {
      pi += 1;
      vi += 1;
    } else if (pi < pattern.length && pattern[pi] === "*") {
      starIdx = pi;
      matchIdx = vi;
      pi += 1;
    } else if (starIdx !== -1) {
      pi = starIdx + 1;
      matchIdx += 1;
      vi = matchIdx;
    } else {
      return false;
    }
  }
  while (pi < pattern.length && pattern[pi] === "*") {
    pi += 1;
  }
  return pi === pattern.length;
}

/**
 * Evaluates per-key model or provider access patterns.
 * Empty list allows all; leading '-' excludes and wins over includes.
 */
export function matchesPatternList(patterns, value) {
  if (!Array.isArray(patterns) || patterns.length === 0) return true;
  let hasInclude = false;
  let included = false;
  for (const raw of patterns) {
    const p = String(raw ?? "").trim();
    if (!p) continue;
    if (p.startsWith("-")) {
      const excl = p.slice(1);
      if (!excl) continue;
      if (matchGlob(excl, value)) return false;
      continue;
    }
    hasInclude = true;
    if (!included && matchGlob(p, value)) {
      included = true;
    }
  }
  if (!hasInclude) return true;
  return included;
}

export function validateAccessPattern(raw) {
  const pattern = String(raw ?? "").trim();
  if (!pattern) return "Pattern cannot be empty.";
  if (pattern === "-" || pattern.startsWith("--") || (pattern.startsWith("-") && !pattern.slice(1).trim())) {
    return "Leading '-' must be followed by a non-empty pattern.";
  }
  if (pattern.includes(",")) {
    return "Commas are not allowed inside a single pattern.";
  }
  for (let i = 0; i < pattern.length; i += 1) {
    const code = pattern.charCodeAt(i);
    if (code <= 32 || code === 127 || /\s/.test(pattern[i])) {
      return "Whitespace and control characters are not allowed.";
    }
  }
  if (pattern.length > MAX_ACCESS_PATTERN_LENGTH) {
    return `Pattern exceeds ${MAX_ACCESS_PATTERN_LENGTH} characters.`;
  }
  const stars = (pattern.match(/\*/g) || []).length;
  if (stars > MAX_ACCESS_PATTERN_WILDCARDS) {
    return `At most ${MAX_ACCESS_PATTERN_WILDCARDS} '*' wildcards are allowed.`;
  }
  return null;
}

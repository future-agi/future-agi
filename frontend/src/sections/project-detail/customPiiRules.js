// Client-side preview of per-project custom PII masking rules.
// Patterns use Go RE2 syntax (the server validates and enforces them); this
// translates the common RE2 spellings to JavaScript for a live preview only.

export const MAX_CUSTOM_PII_RULES = 20;
export const MAX_CUSTOM_PII_PATTERN_LENGTH = 512;
// The preview runs a backtracking engine in the tab: keep its input small and
// wait for typing to pause before evaluating.
export const MAX_CUSTOM_PII_PREVIEW_LENGTH = 2000;
export const CUSTOM_PII_PREVIEW_DEBOUNCE_MS = 250;

// The server (Go RE2 and Python) uses ASCII classes; JavaScript's \s also
// matches \v and Unicode spaces, so translate to the explicit sets.
const GO_SPACE = "\\t\\n\\f\\r ";
const OUTSIDE_CLASS = {
  s: `[${GO_SPACE}]`,
  S: `[^${GO_SPACE}]`,
  d: "[0-9]",
  D: "[^0-9]",
  w: "[0-9A-Za-z_]",
  W: "[^0-9A-Za-z_]",
};
const INSIDE_CLASS = { s: GO_SPACE, d: "0-9", w: "0-9A-Za-z_" };

function translateClasses(source) {
  let out = "";
  let inClass = false;
  for (let i = 0; i < source.length; i += 1) {
    const c = source[i];
    if (c === "\\" && i + 1 < source.length) {
      const e = source[i + 1];
      i += 1;
      const table = inClass ? INSIDE_CLASS : OUTSIDE_CLASS;
      if (table[e]) {
        out += table[e];
      } else if (inClass && "SDW".includes(e)) {
        // A negated class inside a class has no exact ASCII spelling here.
        throw new Error("unsupported in preview");
      } else {
        out += c + e;
      }
    } else {
      if (c === "[" && !inClass) inClass = true;
      else if (c === "]" && inClass) inClass = false;
      out += c;
    }
  }
  return out;
}

// Unbounded repetition of a group that itself repeats or alternates, e.g.
// (a+)+ or (a|aa)*. The server rejects these; the preview must not run them.
function hasNestedRepetition(source) {
  const stack = [];
  let inClass = false;
  for (let i = 0; i < source.length; i += 1) {
    const c = source[i];
    if (c === "\\") {
      i += 1; // an escape is one atom
      continue;
    }
    if (inClass) {
      if (c === "]") inClass = false;
      continue;
    }
    if (c === "[") inClass = true;
    else if (c === "(") stack.push(false);
    else if (c === ")") {
      const risky = stack.pop();
      const next = source.slice(i + 1);
      if (risky === "risky" && /^(?:[*+]|\{\d+,\})/.test(next)) return true;
      if (risky === "risky" && stack.length) stack[stack.length - 1] = "risky";
    } else if ("*+?{|".includes(c) && stack.length) {
      stack[stack.length - 1] = "risky";
    }
  }
  return false;
}

function toJsRegExp(pattern) {
  let source = pattern;
  let flags = "g";
  const leading = /^\(\?([ims]+)\)/.exec(source);
  if (leading) {
    flags += leading[1];
    source = source.slice(leading[0].length);
  }
  if (hasNestedRepetition(source)) {
    throw new Error("unsafe in preview");
  }
  source = translateClasses(
    source
      .replace(/\\z/g, "$")
      .replace(/\\A/g, "^")
      .replace(/\(\?P</g, "(?<"),
  );
  // RE2 $ is end of text unless (?m); JavaScript's $ matches the same way.
  return new RegExp(source, flags);
}

/**
 * Apply rules in order with literal replacements.
 * @returns {{text: string, invalid: string[]}} masked text and names of rules
 *   the preview could not evaluate.
 */
export function previewCustomPiiRules(text, rules) {
  const invalid = [];
  let output = (text ?? "").slice(0, MAX_CUSTOM_PII_PREVIEW_LENGTH);
  (rules ?? []).forEach((rule) => {
    if (!rule?.regex) {
      return;
    }
    let re;
    try {
      re = toJsRegExp(rule.regex);
    } catch {
      invalid.push(rule.name);
      return;
    }
    // A function replacement keeps "$1" literal, matching the server.
    output = output.replace(re, () => rule.replacement ?? "");
  });
  return { text: output, invalid };
}

// Opt-in normalization for builder chat markdown and simple inline LaTeX tokens.
//
// Two-stage design for strict O(N) performance and zero code corruption:
// 1. `normalizeBuilderBlocks(text)` runs before markdown parsing with a linear
//    fence/indented-code/table/backtick scanner to recover flattened single-line
//    ATX headings (`##..######`) and inline bold bullets (`- **Label:**`) while
//    leaving indented fences (inside lists), 4-space indented code blocks,
//    inline code spans, and GFM table rows untouched.
// 2. `remarkNormalizeLatex` runs as a remark plugin on mdast `text` nodes AFTER
//    CommonMark/GFM parsing, so fenced code blocks, indented code, multiline
//    inline code spans, and URLs are never visited and underscores inside math
//    cannot create stray italics.

const MAX_LATEX_EXPR_LENGTH = 512;

const LATEX_SYMBOLS = Object.freeze({
  alpha: "α",
  beta: "β",
  gamma: "γ",
  delta: "δ",
  epsilon: "ε",
  varepsilon: "ε",
  zeta: "ζ",
  eta: "η",
  theta: "θ",
  vartheta: "θ",
  iota: "ι",
  kappa: "κ",
  lambda: "λ",
  mu: "μ",
  nu: "ν",
  xi: "ξ",
  pi: "π",
  rho: "ρ",
  sigma: "σ",
  tau: "τ",
  upsilon: "υ",
  phi: "φ",
  varphi: "φ",
  chi: "χ",
  psi: "ψ",
  omega: "ω",
  Gamma: "Γ",
  Delta: "Δ",
  Theta: "Θ",
  Lambda: "Λ",
  Xi: "Ξ",
  Pi: "Π",
  Sigma: "Σ",
  Phi: "Φ",
  Psi: "Ψ",
  Omega: "Ω",
  le: "≤",
  leq: "≤",
  ge: "≥",
  geq: "≥",
  ne: "≠",
  neq: "≠",
  approx: "≈",
  sim: "~",
  simeq: "≃",
  equiv: "≡",
  pm: "±",
  mp: "∓",
  times: "×",
  cdot: "·",
  div: "÷",
  infty: "∞",
  partial: "∂",
  nabla: "∇",
  sum: "∑",
  prod: "∏",
  to: "→",
  rightarrow: "→",
  leftarrow: "←",
  leftrightarrow: "↔",
  Rightarrow: "⇒",
  Leftarrow: "⇐",
  Leftrightarrow: "⇔",
  in: "∈",
  notin: "∉",
  subset: "⊂",
  subseteq: "⊆",
  supset: "⊃",
  supseteq: "⊇",
  cup: "∪",
  cap: "∩",
  forall: "∀",
  exists: "∃",
  neg: "¬",
  lnot: "¬",
  land: "∧",
  lor: "∨",
  deg: "°",
  circ: "°",
  ldots: "…",
  cdots: "…",
  dots: "…",
});

const SUPERSCRIPT_CHAR = Object.freeze({
  "0": "⁰",
  "1": "¹",
  "2": "²",
  "3": "³",
  "4": "⁴",
  "5": "⁵",
  "6": "⁶",
  "7": "⁷",
  "8": "⁸",
  "9": "⁹",
  "-": "⁻",
  "+": "⁺",
});

const TEXT_WRAPPER_RE =
  /\\(?:text|textrm|textbf|textit|mathrm|mathbf|mathit|mathsf|mathtt|operatorname|mathcal)\{([^{}]*)\}/g;

const UNKNOWN_MACRO_RE = /(?:^|[^\\])\\[A-Za-z]+/;

function toSuperscriptDigits(str) {
  let out = "";
  for (let i = 0; i < str.length; i += 1) {
    const mapped = SUPERSCRIPT_CHAR[str[i]];
    if (!mapped) return null;
    out += mapped;
  }
  return out;
}

/**
 * Format a single LaTeX math expression into readable Unicode prose.
 * Returns `null` when an unknown LaTeX `\macro` or unbalanced braces remain,
 * signaling the caller to preserve the original delimited source verbatim.
 */
export function formatLatexExpression(raw) {
  if (typeof raw !== "string") return null;
  let expr = raw.trim();
  if (!expr || expr.length > MAX_LATEX_EXPR_LENGTH) return null;

  // Strip \left / \right sizing prefixes while keeping their delimiter.
  expr = expr.replace(/\\(?:left|right)([()[\]|.]|\\[{}])/g, (_, delim) =>
    delim === "." ? "" : delim,
  );

  // Unwrap simple text/font macros (up to 3 passes for nested wrappers).
  for (let i = 0; i < 3; i += 1) {
    const next = expr.replace(TEXT_WRAPPER_RE, "$1");
    if (next === expr) break;
    expr = next;
  }

  // Render simple fractions as a/b.
  expr = expr.replace(/\\frac\{([^{}]+)\}\{([^{}]+)\}/g, "$1/$2");

  // Render \sqrt{x} cleanly as √x (single token) or √(expr).
  expr = expr.replace(/\\sqrt\{([^{}]+)\}/g, (_, inner) => {
    const trimmed = inner.trim();
    return /^[A-Za-z0-9]+$/.test(trimmed) ? `√${trimmed}` : `√(${trimmed})`;
  });

  // Degree notation: ^\circ or ^{\circ}.
  expr = expr.replace(/\^(?:\{\\circ\}|\\circ\b)/g, "°");

  // Replace known LaTeX symbol commands.
  expr = expr.replace(/\\([A-Za-z]+)(?![A-Za-z])/g, (match, cmd) =>
    Object.prototype.hasOwnProperty.call(LATEX_SYMBOLS, cmd)
      ? LATEX_SYMBOLS[cmd]
      : match,
  );

  // If any unknown LaTeX command (e.g. \hat, \mathbb, \log) remains, bail out
  // so the caller preserves the original delimited LaTeX verbatim.
  if (UNKNOWN_MACRO_RE.test(expr)) return null;

  // Escaped punctuation and thin math spaces.
  expr = expr
    .replace(/\\%/g, "%")
    .replace(/\\_/g, "_")
    .replace(/\\&/g, "&")
    .replace(/\\\$/g, "$")
    .replace(/\\\{/g, "{")
    .replace(/\\\}/g, "}")
    .replace(/\\[,;: ]/g, " ")
    .replace(/\\!/g, "");

  // Convert complete integer superscript groups:
  // - Braced signed/multi-digit integers: ^{32} -> ³², ^{-10} -> ⁻¹⁰
  // - Unbraced single digit NOT followed by another word char or brace: ^2 -> ²
  expr = expr.replace(
    /\^\{([+-]?\d+)\}/g,
    (match, digits) => toSuperscriptDigits(digits) || match,
  );
  expr = expr.replace(
    /\^(\d)(?![A-Za-z0-9{])/g,
    (match, digit) => toSuperscriptDigits(digit) || match,
  );

  // Non-numeric braced exponents (e.g. x^{1/2}, x^{2n}) become unambiguous x^(1/2), x^(2n).
  expr = expr.replace(/\^\{([^{}]+)\}/g, "^($1)");

  // Simple braced subscripts (e.g. x_{max} -> x_max).
  expr = expr.replace(/_\{([^{}]+)\}/g, "_$1");

  // Bail out if stray unescaped braces remain from unsupported LaTeX syntax.
  if (expr.includes("{") || expr.includes("}")) return null;

  return expr.replace(/[ \t]{2,}/g, " ").trim() || null;
}

function isDigit(ch) {
  return ch >= "0" && ch <= "9";
}

function looksLikeInlineLatex(content) {
  if (!content || content.length > MAX_LATEX_EXPR_LENGTH) return false;
  if (/^\s|\s$/.test(content)) return false;
  // Never match dangling binary operators like `$SRC_DIR/$` or `$A=$`.
  if (/[=/+-]$/.test(content)) return false;

  const hasLatexCommand = /\\[A-Za-z]+|\\[%_,;:!&{}]/.test(content);
  if (hasLatexCommand) return true;

  // Reject shell-variable identifiers (e.g. MY_VAR, SRC_DIR) without LaTeX commands.
  if (/\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b/.test(content)) return false;

  if (/[A-Za-z0-9)][_^](?:\{[^{}]+\}|[A-Za-z0-9+-])/.test(content)) return true;

  if (
    content.length <= 48 &&
    /[=<>±×÷≤≥≠≈]/.test(content) &&
    /[A-Za-z]/.test(content) &&
    !/\b(?:and|or|to|from|between)\b/i.test(content)
  ) {
    return true;
  }
  return false;
}

/**
 * Strictly O(N) linear scanner for display (`$$...$$`, `\[...\]`) and inline
 * (`\(...\)`, `$...$`) LaTeX inside a single markdown AST text node.
 */
export function normalizeLatexInText(text) {
  if (typeof text !== "string" || !text) return text || "";
  if (!text.includes("$") && !text.includes("\\")) return text;

  const len = text.length;
  let out = "";
  let i = 0;
  let noMoreDoubleDollar = false;
  let noMoreDisplayBracket = false;
  let noMoreInlineParen = false;
  let noMoreSingleDollar = false;

  while (i < len) {
    const ch = text[i];

    // Display math: $$...$$
    if (
      ch === "$" &&
      i + 1 < len &&
      text[i + 1] === "$" &&
      (i === 0 || text[i - 1] !== "\\") &&
      !noMoreDoubleDollar
    ) {
      const close = text.indexOf("$$", i + 2);
      if (close === -1) {
        noMoreDoubleDollar = true;
      } else {
        const formatted = formatLatexExpression(text.slice(i + 2, close));
        if (formatted) {
          out += formatted;
          i = close + 2;
          continue;
        }
      }
      out += "$$";
      i += 2;
      continue;
    }

    // Display math: \[...\]
    if (
      ch === "\\" &&
      i + 1 < len &&
      text[i + 1] === "[" &&
      !noMoreDisplayBracket
    ) {
      const close = text.indexOf("\\]", i + 2);
      if (close === -1) {
        noMoreDisplayBracket = true;
      } else {
        const formatted = formatLatexExpression(text.slice(i + 2, close));
        if (formatted) {
          out += formatted;
          i = close + 2;
          continue;
        }
      }
      out += "\\[";
      i += 2;
      continue;
    }

    // Inline math: \(...\)
    if (
      ch === "\\" &&
      i + 1 < len &&
      text[i + 1] === "(" &&
      !noMoreInlineParen
    ) {
      const close = text.indexOf("\\)", i + 2);
      if (close === -1) {
        noMoreInlineParen = true;
      } else {
        const inner = text.slice(i + 2, close);
        if (!inner.includes("\n")) {
          const formatted = formatLatexExpression(inner);
          if (formatted) {
            out += formatted;
            i = close + 2;
            continue;
          }
        }
      }
      out += "\\(";
      i += 2;
      continue;
    }

    // Single-dollar inline math: $...$ (guarded against currency & shell vars)
    if (ch === "$" && !noMoreSingleDollar) {
      const prev = i > 0 ? text[i - 1] : "";
      if (prev !== "\\" && !isDigit(prev)) {
        const close = text.indexOf("$", i + 1);
        if (close === -1) {
          noMoreSingleDollar = true;
        } else {
          const next = close + 1 < len ? text[close + 1] : "";
          const inner = text.slice(i + 1, close);
          if (
            next !== "$" &&
            !isDigit(next) &&
            !inner.includes("\n") &&
            looksLikeInlineLatex(inner)
          ) {
            const formatted = formatLatexExpression(inner);
            if (formatted) {
              out += formatted;
              i = close + 1;
              continue;
            }
          }
        }
      }
    }

    out += ch;
    i += 1;
  }

  return out;
}

/** Remark plugin that normalizes inline LaTeX only inside AST `text` nodes. */
export const remarkNormalizeLatex = () => (tree) => {
  const walk = (node) => {
    if (!node || typeof node !== "object") return;
    if (node.type === "text" && typeof node.value === "string") {
      node.value = normalizeLatexInText(node.value);
      return;
    }
    if (Array.isArray(node.children)) {
      for (let i = 0; i < node.children.length; i += 1) {
        walk(node.children[i]);
      }
    }
  };
  walk(tree);
};

// ── Linear block-level normalizer for flattened builder prose ────────────────

/**
 * Strictly O(N) backtick-span splitter for a single line.
 * Returns `{ segments: Array<{ isCode: boolean, text: string }>, unclosedLen: number }`.
 */
function splitLineInlineCode(line) {
  const len = line.length;
  const runs = [];
  const runsByLen = new Map();

  let i = 0;
  while (i < len) {
    if (line[i] === "`") {
      const start = i;
      while (i < len && line[i] === "`") i += 1;
      const runLen = i - start;
      const idx = runs.length;
      runs.push({ start, end: i, len: runLen });
      let bucket = runsByLen.get(runLen);
      if (!bucket) {
        bucket = [];
        runsByLen.set(runLen, bucket);
      }
      bucket.push(idx);
    } else {
      i += 1;
    }
  }

  if (runs.length === 0) {
    return [{ isCode: false, text: line }];
  }

  const nextCursorByLen = new Map();
  const segments = [];
  let cursor = 0;

  for (let r = 0; r < runs.length; r += 1) {
    const open = runs[r];
    if (open.start < cursor) continue;

    const bucket = runsByLen.get(open.len);
    let pos = nextCursorByLen.get(open.len) || 0;
    while (pos < bucket.length && bucket[pos] <= r) pos += 1;
    nextCursorByLen.set(open.len, pos);

    if (pos < bucket.length) {
      const close = runs[bucket[pos]];
      nextCursorByLen.set(open.len, pos + 1);
      if (open.start > cursor) {
        segments.push({ isCode: false, text: line.slice(cursor, open.start) });
      }
      segments.push({ isCode: true, text: line.slice(open.start, close.end) });
      cursor = close.end;
    }
  }

  if (cursor < len) {
    segments.push({ isCode: false, text: line.slice(cursor) });
  }
  return segments;
}

const FENCE_OPEN_RE = /^[\t ]*(?:(?:[-*+]|\d+[.)])[\t ]+)?(`{3,}|~{3,})/;

function detectFenceOpen(line) {
  const match = FENCE_OPEN_RE.exec(line);
  if (!match) return null;
  const marker = match[1];
  const ch = marker[0];
  // CommonMark: backtick info strings cannot contain backticks.
  if (ch === "`" && line.slice(match.index + match[0].length).includes("`")) {
    return null;
  }
  return { ch, len: marker.length };
}

function isFenceClose(line, fence) {
  const trimmed = line.trim();
  if (trimmed.length < fence.len) return false;
  for (let i = 0; i < trimmed.length; i += 1) {
    if (trimmed[i] !== fence.ch) return false;
  }
  return true;
}

function isIndentedCodeLine(line) {
  return line.startsWith("    ") || line.startsWith("\t");
}

function isGfmTableRow(line) {
  const trimmed = line.trim();
  if (!trimmed.includes("|")) return false;
  if (trimmed.startsWith("|") || trimmed.endsWith("|")) return true;
  // Pipe-separated table row without outer pipes (e.g. "Col A | Col B")
  return /\S[ \t]+\|[ \t]+\S/.test(trimmed);
}

function normalizeProseChunk(chunk, isLineStart) {
  let out = chunk;

  // Promote flattened inline ATX headings (## .. ######) after sentence punctuation
  // onto their own paragraph block.
  out = out.replace(/([.!?:;)])[ \t]+(#{2,6}[ \t]+\S)/g, "$1\n\n$2");

  // Break an inline bullet list immediately appended to an ATX heading ending with ":".
  // Only match headings that actually begin a line (either at original line start or
  // just promoted onto a new line by the rule above).
  const headingBulletRe = isLineStart
    ? /(^[ \t]*#{1,6}[^\n]*?:)[ \t]+([-*][ \t]+\S)/gm
    : /(\n[ \t]*#{1,6}[^\n]*?:)[ \t]+([-*][ \t]+\S)/g;
  out = out.replace(headingBulletRe, "$1\n\n$2");

  // Break subsequent inline bold-prefixed bullets after sentence-ending punctuation
  // (`.`, `!`, `?` only — NOT `)`, so `Range (1-10) - **bold**` stays intact).
  out = out.replace(/([.!?])[ \t]+(-[ \t]+\*\*[^*\n]+\*\*)/g, "$1\n$2");

  return out;
}

/**
 * Recover flattened single-line builder headings & bullet lists in strict O(N) time
 * without touching fenced code blocks (including indented fences inside lists),
 * 4-space indented code blocks, inline code spans, or GFM table rows.
 */
export function normalizeBuilderBlocks(text) {
  if (typeof text !== "string" || !text) return "";

  const lines = text.split("\n");
  let activeFence = null;

  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i];

    if (activeFence) {
      if (isFenceClose(line, activeFence)) activeFence = null;
      continue;
    }

    const opened = detectFenceOpen(line);
    if (opened) {
      activeFence = opened;
      continue;
    }

    if (isIndentedCodeLine(line) || isGfmTableRow(line)) {
      continue;
    }

    // Fast path: skip lines with neither inline heading nor bullet markers.
    if (!line.includes("##") && !line.includes(" - ") && !line.includes(" * ")) {
      continue;
    }

    const segments = splitLineInlineCode(line);
    let rebuilt = "";
    for (let s = 0; s < segments.length; s += 1) {
      const seg = segments[s];
      if (seg.isCode) {
        rebuilt += seg.text;
      } else {
        rebuilt += normalizeProseChunk(seg.text, s === 0);
      }
    }
    lines[i] = rebuilt;
  }

  return lines.join("\n");
}

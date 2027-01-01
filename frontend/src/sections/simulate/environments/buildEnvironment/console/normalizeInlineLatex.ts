// Converts common inline LaTeX math symbols in chat prose (e.g. `$\rightarrow$`,
// `\(a \ge b\)`) to clean Unicode while leaving fenced code blocks, inline code
// spans, currency amounts (`$100`), shell variables (`$HOME`), and unsupported
// LaTeX formulas untouched.

const LATEX_SYMBOLS: Record<string, string> = {
  // Arrows
  rightarrow: "→",
  to: "→",
  leftarrow: "←",
  gets: "←",
  leftrightarrow: "↔",
  Rightarrow: "⇒",
  implies: "⇒",
  Leftarrow: "⇐",
  Leftrightarrow: "⇔",
  iff: "⇔",
  longrightarrow: "⟶",
  longleftarrow: "⟵",
  longleftrightarrow: "⟷",
  Longrightarrow: "⟹",
  Longleftarrow: "⟸",
  Longleftrightarrow: "⟺",
  mapsto: "↦",
  uparrow: "↑",
  downarrow: "↓",
  updownarrow: "↕",
  nearrow: "↗",
  searrow: "↘",
  swarrow: "↙",
  nwarrow: "↖",

  // Relations & comparisons
  ge: "≥",
  geq: "≥",
  geqslant: "≥",
  le: "≤",
  leq: "≤",
  leqslant: "≤",
  ne: "≠",
  neq: "≠",
  approx: "≈",
  equiv: "≡",
  sim: "∼",
  simeq: "≃",
  cong: "≅",
  propto: "∝",
  ll: "≪",
  gg: "≫",
  in: "∈",
  notin: "∉",
  ni: "∋",
  subset: "⊂",
  subseteq: "⊆",
  supset: "⊃",
  supseteq: "⊇",

  // Arithmetic, logic & set operators
  times: "×",
  cdot: "·",
  div: "÷",
  pm: "±",
  mp: "∓",
  ast: "∗",
  star: "★",
  circ: "∘",
  bullet: "•",
  oplus: "⊕",
  otimes: "⊗",
  cup: "∪",
  cap: "∩",
  setminus: "∖",
  land: "∧",
  wedge: "∧",
  lor: "∨",
  vee: "∨",
  neg: "¬",
  lnot: "¬",

  // Quantifiers, calculus & misc symbols
  forall: "∀",
  exists: "∃",
  nexists: "∄",
  emptyset: "∅",
  varnothing: "∅",
  infty: "∞",
  partial: "∂",
  nabla: "∇",
  therefore: "∴",
  because: "∵",
  angle: "∠",
  degree: "°",
  prime: "′",
  checkmark: "✓",
  dots: "…",
  ldots: "…",
  cdots: "⋯",
  vdots: "⋮",
  ddots: "⋱",

  // Spacing
  quad: " ",
  qquad: "  ",

  // Greek letters
  alpha: "α",
  beta: "β",
  gamma: "γ",
  delta: "δ",
  epsilon: "ε",
  varepsilon: "ε",
  zeta: "ζ",
  eta: "η",
  theta: "θ",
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
};

const TEXT_WRAPPER_RE =
  /\\(?:text|mathrm|textbf|textit|operatorname)\{([^{}]*)\}/g;
const ESCAPED_PUNCT_RE = /\\([%_&#{},;:!])/g;
const SYMBOL_CMD_RE = /\\([a-zA-Z]+)(?![a-zA-Z])/g;

const ESCAPED_PUNCT_MAP: Record<string, string> = {
  "%": "%",
  _: "_",
  "&": "&",
  "#": "#",
  "{": "{",
  "}": "}",
  ",": " ",
  ";": " ",
  ":": " ",
  "!": "",
};

const isDigit = (ch: string | undefined): boolean =>
  ch !== undefined && ch >= "0" && ch <= "9";

/** Count consecutive backslashes immediately before `index`. */
function precedingBackslashes(text: string, index: number): number {
  let count = 0;
  for (let j = index - 1; j >= 0 && text[j] === "\\"; j -= 1) {
    count += 1;
  }
  return count;
}

const isEscaped = (text: string, index: number): boolean =>
  precedingBackslashes(text, index) % 2 === 1;

/**
 * Converts the inner body of a single math span (`$...$`, `$$...$$`, `\(...\)`).
 * Returns `null` when the span contains no recognized LaTeX command or retains
 * an unsupported LaTeX command (so currency, variables, and complex TeX stay raw).
 */
function convertLatexExpression(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed || !trimmed.includes("\\")) return null;

  let replaced = false;
  let result = trimmed.replace(TEXT_WRAPPER_RE, (_match, inner: string) => {
    replaced = true;
    return inner;
  });

  result = result.replace(ESCAPED_PUNCT_RE, (_match, ch: string) => {
    replaced = true;
    return ESCAPED_PUNCT_MAP[ch] ?? ch;
  });

  let hasUnsupported = false;
  result = result.replace(SYMBOL_CMD_RE, (match, name: string) => {
    if (Object.prototype.hasOwnProperty.call(LATEX_SYMBOLS, name)) {
      replaced = true;
      return LATEX_SYMBOLS[name];
    }
    hasUnsupported = true;
    return match;
  });

  if (!replaced || hasUnsupported) return null;

  return result.replace(/[ \t]{2,}/g, " ").trim();
}

/** Check if a line starting at `pos` opens a CommonMark fenced code block. */
function matchFenceOpen(
  text: string,
  pos: number,
): { char: string; len: number; lineEnd: number } | null {
  let lineEnd = text.indexOf("\n", pos);
  if (lineEnd === -1) lineEnd = text.length;
  const line = text.slice(pos, lineEnd);
  const match = line.match(/^ {0,3}(`{3,}|~{3,})(.*)$/);
  if (!match) return null;
  const fence = match[1];
  const info = match[2];
  // CommonMark: backtick fence info strings cannot contain backticks.
  if (fence[0] === "`" && info.includes("`")) return null;
  return { char: fence[0], len: fence.length, lineEnd };
}

/** Check if a line starting at `pos` closes an active fenced code block. */
function isFenceClose(
  text: string,
  pos: number,
  fenceChar: string,
  fenceLen: number,
): number {
  let lineEnd = text.indexOf("\n", pos);
  if (lineEnd === -1) lineEnd = text.length;
  const line = text.slice(pos, lineEnd);
  let i = 0;
  while (i < line.length && i < 3 && line[i] === " ") i += 1;
  let run = 0;
  while (i + run < line.length && line[i + run] === fenceChar) run += 1;
  if (run < fenceLen) return -1;
  const rest = line.slice(i + run);
  return /^[ \t\r]*$/.test(rest) ? lineEnd : -1;
}

/**
 * Find the matching closing run of `runLen` backticks for an inline code span,
 * starting search at `from`. Returns the index immediately after the closing
 * run, or -1 if unclosed.
 */
function findInlineCodeEnd(text: string, from: number, runLen: number): number {
  let i = from;
  while (i < text.length) {
    if (text[i] === "`") {
      let end = i;
      while (end < text.length && text[end] === "`") end += 1;
      if (end - i === runLen) return end;
      i = end;
    } else {
      i += 1;
    }
  }
  return -1;
}

/** Find the closing `\)` on the same line (not escaped). */
function findParenMathEnd(text: string, from: number): number {
  for (let i = from; i < text.length - 1; i += 1) {
    if (text[i] === "\n") return -1;
    if (text[i] === "\\" && text[i + 1] === ")" && !isEscaped(text, i)) {
      return i;
    }
  }
  return -1;
}

/** Find the closing `$` for single-dollar inline math on the same line. */
function findSingleDollarEnd(text: string, from: number): number {
  for (let i = from; i < text.length; i += 1) {
    const ch = text[i];
    if (ch === "\n" || ch === "`") return -1;
    if (ch === "$" && !isEscaped(text, i)) {
      // Never steal the `$` of a trailing currency amount like `$100`.
      if (isDigit(text[i + 1])) return -1;
      return i;
    }
  }
  return -1;
}

/** Find the closing `$$` on the same line (not escaped). */
function findDoubleDollarEnd(text: string, from: number): number {
  for (let i = from; i < text.length - 1; i += 1) {
    if (text[i] === "\n" || text[i] === "`") return -1;
    if (text[i] === "$" && text[i + 1] === "$" && !isEscaped(text, i)) {
      return i;
    }
  }
  return -1;
}

/**
 * Normalizes common inline LaTeX math notation (such as `$\rightarrow$`,
 * `$\ge$`, `\(x \neq y\)`) into Unicode characters for Markdown prose,
 * without touching fenced code blocks, inline code spans, currency amounts,
 * or shell variables.
 */
export function normalizeInlineLatex(text: string): string {
  if (!text || (!text.includes("$") && !text.includes("\\("))) {
    return text;
  }

  let out = "";
  let i = 0;

  while (i < text.length) {
    // 1. Fenced code block at start of line
    if (i === 0 || text[i - 1] === "\n") {
      const fence = matchFenceOpen(text, i);
      if (fence) {
        let pos = fence.lineEnd < text.length ? fence.lineEnd + 1 : text.length;
        while (pos < text.length) {
          const closeEnd = isFenceClose(text, pos, fence.char, fence.len);
          if (closeEnd !== -1) {
            pos = closeEnd < text.length ? closeEnd + 1 : text.length;
            break;
          }
          const nextNl = text.indexOf("\n", pos);
          pos = nextNl === -1 ? text.length : nextNl + 1;
        }
        out += text.slice(i, pos);
        i = pos;
        continue;
      }
    }

    const ch = text[i];

    // 2. Inline code span (`...`, ``...``, etc.)
    if (ch === "`") {
      let runEnd = i;
      while (runEnd < text.length && text[runEnd] === "`") runEnd += 1;
      const runLen = runEnd - i;
      const closeAfter = findInlineCodeEnd(text, runEnd, runLen);
      if (closeAfter !== -1) {
        out += text.slice(i, closeAfter);
        i = closeAfter;
      } else {
        out += text.slice(i, runEnd);
        i = runEnd;
      }
      continue;
    }

    // 3. Inline LaTeX `\(...\)`
    if (ch === "\\" && text[i + 1] === "(" && !isEscaped(text, i)) {
      const closeIdx = findParenMathEnd(text, i + 2);
      if (closeIdx !== -1) {
        const converted = convertLatexExpression(text.slice(i + 2, closeIdx));
        if (converted !== null) {
          out += converted;
          i = closeIdx + 2;
          continue;
        }
      }
      out += "\\(";
      i += 2;
      continue;
    }

    // 4. Dollar-delimited math (`$$...$$` or `$...$`)
    if (ch === "$" && !isEscaped(text, i)) {
      if (text[i + 1] === "$") {
        const closeIdx = findDoubleDollarEnd(text, i + 2);
        if (closeIdx !== -1) {
          const converted = convertLatexExpression(text.slice(i + 2, closeIdx));
          if (converted !== null) {
            out += converted;
            i = closeIdx + 2;
            continue;
          }
        }
        out += "$$";
        i += 2;
        continue;
      }

      const closeIdx = findSingleDollarEnd(text, i + 1);
      if (closeIdx !== -1) {
        const converted = convertLatexExpression(text.slice(i + 1, closeIdx));
        if (converted !== null) {
          out += converted;
          i = closeIdx + 1;
          continue;
        }
      }
      // Not a valid LaTeX span (e.g. `$100` or `$HOME`): emit `$` and advance
      // by 1 so a later `$\rightarrow$` on the same line still parses cleanly.
      out += "$";
      i += 1;
      continue;
    }

    out += ch;
    i += 1;
  }

  return out;
}

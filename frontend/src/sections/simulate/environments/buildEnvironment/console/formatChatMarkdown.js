// Normalize LLM-authored markdown and simple inline LaTeX tokens for ChatMarkdown
// without touching fenced code blocks, inline code spans, or dollar currency.

const CODE_SEGMENT_RE =
  /(^|\n)(`{3,}|~{3,})[^\n]*\n[\s\S]*?(?:\n\2[ \t]*(?=\n|$)|$)|(`+)[^\n]*?\3/g;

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
  sqrt: "√",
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

const SUPERSCRIPTS = Object.freeze({
  "0": "⁰",
  "1": "¹",
  "2": "²",
  "3": "³",
  "-1": "⁻¹",
});

const TEXT_WRAPPER_RE =
  /\\(?:text|textrm|textbf|textit|mathrm|mathbf|mathit|mathsf|mathtt|operatorname|mathcal)\{([^{}]*)\}/g;

function formatLatexExpression(raw) {
  let expr = String(raw || "").trim();
  if (!expr) return "";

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

  // Degree notation: ^\circ or ^{\circ}.
  expr = expr.replace(/\^(?:\{\\circ\}|\\circ\b)/g, "°");

  // Replace known LaTeX symbol commands.
  expr = expr.replace(/\\([A-Za-z]+)(?![A-Za-z])/g, (match, cmd) =>
    Object.prototype.hasOwnProperty.call(LATEX_SYMBOLS, cmd)
      ? LATEX_SYMBOLS[cmd]
      : match,
  );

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

  // Common simple numeric superscripts (^2, ^3, ^{-1}).
  expr = expr.replace(/\^\{?(-?[0-3])\}?/g, (match, num) =>
    Object.prototype.hasOwnProperty.call(SUPERSCRIPTS, num)
      ? SUPERSCRIPTS[num]
      : match,
  );

  // Unwrap simple grouping braces left over from LaTeX scripts (e.g. _{max}).
  expr = expr.replace(/([_^])\{([^{}]+)\}/g, "$1$2");

  return expr.replace(/[ \t]{2,}/g, " ").trim();
}

function looksLikeInlineLatex(content) {
  if (!content || /^\s|\s$/.test(content)) return false;
  if (/\\[A-Za-z]+|\\[%_,;:!&{}]/.test(content)) return true;
  if (/[A-Za-z0-9)][_^](?:\{[^}]+\}|[A-Za-z0-9+-])/.test(content)) return true;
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

function normalizeLatexInProse(prose) {
  let out = prose;

  // Display math: $$...$$ and \[...\]
  out = out.replace(/\$\$([\s\S]+?)\$\$/g, (match, expr) => {
    const formatted = formatLatexExpression(expr);
    return formatted || match;
  });
  out = out.replace(/\\\[([\s\S]+?)\\\]/g, (match, expr) => {
    const formatted = formatLatexExpression(expr);
    return formatted || match;
  });

  // Explicit inline math: \(...\)
  out = out.replace(/\\\(([^\n]+?)\\\)/g, (match, expr) => {
    const formatted = formatLatexExpression(expr);
    return formatted || match;
  });

  // Single-dollar inline math: $...$ (guarded against currency like $10 and $20).
  out = out.replace(
    /(^|[^\\$\d])\$([^\n$]+?)\$(?!\d)/g,
    (match, prefix, expr) => {
      if (!looksLikeInlineLatex(expr)) return match;
      const formatted = formatLatexExpression(expr);
      return formatted ? `${prefix}${formatted}` : match;
    },
  );

  return out;
}

function normalizeInlineBlockMarkdown(prose) {
  let out = prose;

  // Promote flattened inline ATX headings (## .. ######) after sentence punctuation
  // onto their own paragraph block so ReactMarkdown renders real heading elements.
  out = out.replace(/([.!?:;)])[ \t]+(#{2,6}[ \t]+\S)/g, "$1\n\n$2");

  // Break an inline bullet list immediately appended to a heading ending with ":".
  out = out.replace(/(^[ \t]*#{1,6}[^\n]*?:)[ \t]+([-*][ \t]+\S)/gm, "$1\n\n$2");

  // Break subsequent inline bold-prefixed bullets (". - **Label:**") onto new lines
  // while leaving ordinary hyphenated prose untouched.
  out = out.replace(/([.!?)])[ \t]+(-[ \t]+\*\*[^*\n]+\*\*)/g, "$1\n$2");

  return out;
}

/**
 * Clean simple inline LaTeX tokens and recover flattened single-line heading/bullet
 * markdown while preserving fenced code blocks, inline code spans, and currency.
 */
export function formatChatMarkdown(text) {
  if (typeof text !== "string" || !text) return "";

  let result = "";
  let lastIndex = 0;
  CODE_SEGMENT_RE.lastIndex = 0;
  let match = CODE_SEGMENT_RE.exec(text);

  while (match !== null) {
    if (match.index > lastIndex) {
      const prose = text.slice(lastIndex, match.index);
      result += normalizeInlineBlockMarkdown(normalizeLatexInProse(prose));
    }
    result += match[0];
    lastIndex = match.index + match[0].length;
    match = CODE_SEGMENT_RE.exec(text);
  }

  if (lastIndex < text.length) {
    const tail = text.slice(lastIndex);
    result += normalizeInlineBlockMarkdown(normalizeLatexInProse(tail));
  }

  return result;
}

// Models write "$\ge 98\%$" where a plain "≥ 98%" is meant. The chat draws no
// formulas, so the simple ones become plain text. One that needs more than that
// stays as it was written.

const SIGNS = {
  ge: "≥",
  geq: "≥",
  le: "≤",
  leq: "≤",
  gt: ">",
  lt: "<",
  ne: "≠",
  neq: "≠",
  approx: "≈",
  sim: "~",
  pm: "±",
  times: "×",
  cdot: "·",
  div: "÷",
  to: "→",
  rightarrow: "→",
  leftarrow: "←",
  Rightarrow: "⇒",
  uparrow: "↑",
  downarrow: "↓",
  infty: "∞",
  circ: "°",
  ldots: "…",
  dots: "…",
  sum: "Σ",
  alpha: "α",
  beta: "β",
  gamma: "γ",
  delta: "δ",
  Delta: "Δ",
  epsilon: "ε",
  lambda: "λ",
  mu: "μ",
  pi: "π",
  sigma: "σ",
  tau: "τ",
  theta: "θ",
  quad: " ",
  left: "",
  right: "",
};

const LONGEST = 400;
// Code, which stays as it is; then \$, which is no formula; then a formula in
// $$…$$, \[…\], $…$ or \(…\), the last two within one line or table cell.
const PARTS = new RegExp(
  [
    "```[\\s\\S]*?(?:```|$)",
    "~~~[\\s\\S]*?(?:~~~|$)",
    "`[^`\\n]*`",
    "\\\\\\$",
    `\\$\\$([^$|]{1,${LONGEST}})\\$\\$`,
    `\\\\\\[([^|]{1,${LONGEST}}?)\\\\\\]`,
    `\\$(?!\\s)([^$\\n|]{0,${LONGEST}}[^$\\s|])\\$(?!\\d)`,
    `\\\\\\(([^\\n|]{1,${LONGEST}}?)\\\\\\)`,
  ].join("|"),
  "g",
);
// "$5 and A$" is money, and "\[0\]" only a bracket.
const IN_DOLLARS = /\\|^\s*(?:[A-Za-z]\s*)?[<>=~≤≥≈]/;
const IN_BRACKETS = /\\[A-Za-z]/;
// So is "$100 with gpt\_4 or R$": two words in a row, other than in \text{…}.
const TWO_WORDS = /[A-Za-z]{2,}\s+[A-Za-z]/;
const COMMANDS =
  /\\(?:text|mathrm|mathbf|mathit|textbf)\{[^{}]*\}|\\[A-Za-z]+/g;

function toPlainText(formula) {
  const text = formula
    // "2\frac{1}{2}" is two and a half, not 21/2.
    .replace(/(\d)\s*(?=\\d?frac)/g, "$1 ")
    .replace(/\\(?:text|mathrm|mathbf|mathit|textbf)\{([^{}]*)\}/g, "$1")
    .replace(/\\d?frac\{([^{}]*)\}\{([^{}]*)\}/g, (_all, top, bottom) =>
      [top, bottom]
        .map((part) => (/^[\w.%]+$/.test(part) ? part : `(${part})`))
        .join("/"),
    )
    .replace(/[\^_]\{([\w.+-]+|\\circ)\}/g, (all, part) => all[0] + part)
    .replace(/\^\\circ/g, "°")
    .replace(/\\([A-Za-z]+) ?/g, (all, name) =>
      name in SIGNS ? `${SIGNS[name]}${all.endsWith(" ") ? " " : ""}` : all,
    )
    .replace(/\\[,;: ]/g, " ")
    .replace(/\\!/g, "")
    .replace(/\\([%$#&_])/g, "$1")
    .replace(/\s+/g, " ")
    .trim();
  if (/[\\{}]/.test(text)) return null;
  // At the start of a line these would make a quotation, a heading or a list.
  return text.replace(/^(?=[>#+-])/, "\\");
}

/** The markdown text with its simple formulas as plain text. */
export function plainFormulas(markdown) {
  if (!/\$|\\[([]/.test(markdown)) return markdown;
  return markdown.replace(PARTS, (all, display, square, inline, round) => {
    const dollars = display ?? inline;
    const formula = dollars ?? square ?? round;
    const isFormula = dollars === undefined ? IN_BRACKETS : IN_DOLLARS;
    if (formula === undefined || !isFormula.test(formula)) return all;
    if (dollars !== undefined && TWO_WORDS.test(formula.replace(COMMANDS, "")))
      return all;
    return toPlainText(formula) ?? all;
  });
}

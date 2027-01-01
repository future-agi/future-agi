// The executive summary as a list of findings. A run written by the current
// engine carries `summary.findings` (headline, detail, action, severity, refs,
// evidence); older runs only have `summary.key_points[].text`, which is turned
// into the same shape: the first sentence is the headline, the rest the detail.

export const SEVERITIES = ["high", "medium", "low"];

const REF_IN_TEXT = /#(\d+)/g;

// A sentence ends at . ! or ? (optionally closed by a quote or bracket) that is
// followed by whitespace and a capital, a digit or an opening quote. Decimals
// ("11.7s") and "#3." inside a citation group never qualify.
const SENTENCE_END = /[.!?]["”’)]*(?=\s+["“(]?[A-Z0-9])/g;

/** "First sentence. The rest." -> {headline: "First sentence.", rest: "The rest."} */
export function splitFirstSentence(text) {
  const source = String(text || "").trim();
  if (!source) return { headline: "", rest: "" };
  for (const match of source.matchAll(SENTENCE_END)) {
    const end = match.index + match[0].length;
    // An abbreviation ("e.g.", "vs.") is too short to end a headline.
    const before = source.slice(0, match.index);
    if (/\b(?:e\.g|i\.e|vs|etc|approx|incl)$/i.test(before)) continue;
    return {
      headline: source.slice(0, end).trim(),
      rest: source.slice(end).trim(),
    };
  }
  return { headline: source, rest: "" };
}

const toRefs = (refs) =>
  (Array.isArray(refs) ? refs : [])
    .map((r) => ({ ref: Number(r?.ref), unitId: r?.unit_id || "" }))
    .filter((r) => Number.isInteger(r.ref));

const toEvidence = (evidence) =>
  (Array.isArray(evidence) ? evidence : [])
    .filter((e) => e && typeof e.quote === "string" && e.quote.trim())
    .map((e) => ({ unitId: e.unit_id || "", quote: e.quote.trim() }));

/** Numbers cited as "#n" anywhere in the given strings. */
export function refsInText(...texts) {
  const found = new Set();
  texts.forEach((text) => {
    for (const match of String(text || "").matchAll(REF_IN_TEXT))
      found.add(Number(match[1]));
  });
  return found;
}

/**
 * Findings of a summary, in order:
 *   {headline, detail, action, severity, categoryIds, refs: [{ref, unitId}],
 *    trailingRefs: [n] (cited but not mentioned in the text), evidence, legacy}
 */
export function normalizeFindings(summary) {
  if (!summary || summary.error) return [];
  if (Array.isArray(summary.findings) && summary.findings.length) {
    return summary.findings
      .filter((f) => f && (f.headline || f.detail))
      .map((f) => {
        const refs = toRefs(f.refs);
        const mentioned = refsInText(f.headline, f.detail, f.action);
        return {
          headline: String(f.headline || "").trim(),
          detail: String(f.detail || "").trim(),
          action: String(f.action || "").trim(),
          severity: SEVERITIES.includes(f.severity) ? f.severity : null,
          categoryIds: Array.isArray(f.category_ids) ? f.category_ids : [],
          refs,
          trailingRefs: [
            ...new Set(refs.map((r) => r.ref).filter((n) => !mentioned.has(n))),
          ],
          evidence: toEvidence(f.evidence),
          legacy: false,
        };
      });
  }
  return (summary.key_points || [])
    .filter((point) => point && String(point.text || "").trim())
    .map((point) => {
      const { headline, rest } = splitFirstSentence(point.text);
      const refs = toRefs(point.refs);
      const mentioned = refsInText(point.text);
      return {
        headline,
        detail: rest,
        action: "",
        severity: null,
        categoryIds: Array.isArray(point.category_ids)
          ? point.category_ids
          : [],
        refs,
        trailingRefs: [
          ...new Set(refs.map((r) => r.ref).filter((n) => !mentioned.has(n))),
        ],
        evidence: [],
        legacy: true,
      };
    });
}

// Whether quotes on the findings were checked against the examples they
// cite: `summary.verification.quotes`, or for a run written before the
// summary said so, whether any finding carries a quote (only the Insights
// agent's findings do, and their quotes are checked).
const quotesChecked = (summary) =>
  typeof summary?.verification?.quotes === "boolean"
    ? summary.verification.quotes
    : (Array.isArray(summary?.findings) ? summary.findings : []).some(
        (f) => toEvidence(f?.evidence).length > 0,
      );

const counted = (n, one) => `${n} ${n === 1 ? one : `${one}s`}`;

/**
 * What the built-in engine could not check on a report's front because the
 * model did not answer or an example's text is gone (`checks.unchecked`):
 * "2 findings and 1 highlight", or "" when everything was checked.
 */
export function uncheckedParts(summary) {
  const { findings, highlights } = summary?.checks?.unchecked || {};
  return [
    findings > 0 && counted(findings, "finding"),
    highlights > 0 && counted(highlights, "highlight"),
  ]
    .filter(Boolean)
    .join(" and ");
}

// What the checks on a summary left out: findings dropped, and in words those
// that could not be investigated and what could not be checked in full.
const checkCounts = (summary) => {
  const verification = summary?.verification || {};
  const failed = Number(verification.investigations_failed) || 0;
  const unchecked = uncheckedParts(summary);
  return {
    dropped:
      (Number(summary?.dropped_points) || 0) +
      (Number(verification.request_evidence_discarded) || 0),
    open: [
      failed > 0 && `${failed} could not be investigated`,
      unchecked && `${unchecked} could not be checked in full`,
    ].filter(Boolean),
  };
};

// The contract of a run on the Insights agent's v2 engine (`result.engine`).
const V2_CONTRACT = "insights-agent/v2";

// The independent verifier's verdict on the findings shown, read the way the
// engine that wrote the report records it: a v2 run in `verification.status`
// ("verified" only when every one passed), any other run in
// `verification.model_verifier`. "passed", another verdict, or null.
const verifierVerdict = (verification, engine) => {
  if (engine?.kind !== "omega" || engine?.contract !== V2_CONTRACT)
    return verification?.model_verifier || null;
  const status = verification?.status;
  if (status === "verified") return "passed";
  return status === "failed" ? "failed" : null;
};

/**
 * The line under the findings: what they were checked against and what was
 * left out. {text, checked, verifier} where checked is false when the
 * summary or the independent verifier says the findings did not hold up, and
 * verifier is true when an independent model re-checked them. It names only
 * the checks that ran (`summary.verification`): the built-in engine checks a
 * finding's numbers against the statistics and nothing else. `engine` is the
 * run's `result.engine`, which says where the verifier's verdict is recorded.
 */
export function verificationNote(summary, count, engine) {
  const verification = summary?.verification || {};
  const { dropped, open } = checkCounts(summary);
  const tail = [dropped > 0 && `${dropped} dropped`, ...open]
    .filter(Boolean)
    .map((part) => ` · ${part}`)
    .join("");
  const verdict = verifierVerdict(verification, engine);
  if (summary?.verified === false || (verdict && verdict !== "passed"))
    return {
      checked: false,
      verifier: Boolean(verdict),
      text: `These findings could not be confirmed against the report's statistics${tail}`,
    };
  const noun = count === 1 ? "finding" : "findings";
  const against = quotesChecked(summary)
    ? "the report's statistics and the cited examples"
    : "the report's statistics";
  if (verdict === "passed")
    return {
      checked: true,
      verifier: true,
      text: `${count} ${noun} checked by an independent verifier against the statistics and cited examples${tail}`,
    };
  return {
    checked: true,
    verifier: false,
    text: `${count} ${noun} checked against ${against}${tail}`,
  };
}

/**
 * The short form of that line, for "How this report was made":
 * "3 findings verified · 0 dropped". "Verified" only when the independent
 * verifier passed them, read as `verificationNote` reads it. When the checks
 * left no finding, what they dropped: "0 findings retained · 2 dropped", and
 * when the verifier did not pass them, the findings it kept apart:
 * "0 findings retained · 2 not confirmed · 0 dropped". What could not be
 * checked follows, never counted as dropped. Null when there is no summary, or
 * no finding, no verdict against them and nothing left out.
 */
export function checksText(summary, engine) {
  if (!summary || summary.error) return null;
  const count = normalizeFindings(summary).length;
  const { dropped, open } = checkCounts(summary);
  const verdict = verifierVerdict(summary.verification, engine);
  const failed =
    summary.verified === false || Boolean(verdict && verdict !== "passed");
  if (!count && !dropped && !open.length && !failed) return null;
  const verb = !count
    ? "retained"
    : failed
      ? "not confirmed"
      : verdict === "passed"
        ? "verified"
        : "checked";
  // Findings the verifier did not pass are never counted as retained.
  const apart = normalizeFindings(summary.unverified).length;
  return [
    `${count} ${count === 1 ? "finding" : "findings"} ${verb}`,
    !count && failed && (apart ? `${apart} not confirmed` : "not confirmed"),
    `${dropped} dropped`,
    ...open,
  ]
    .filter(Boolean)
    .join(" · ");
}

/**
 * Findings most severe first: high, medium, low, then those with no
 * severity. Findings of the same severity keep their order.
 */
export function bySeverity(findings) {
  const rank = (finding) => {
    const at = SEVERITIES.indexOf(finding?.severity);
    return at === -1 ? SEVERITIES.length : at;
  };
  return (findings || [])
    .map((finding, index) => ({ finding, index }))
    .sort((a, b) => rank(a.finding) - rank(b.finding) || a.index - b.index)
    .map(({ finding }) => finding);
}

/** A highlight's card title: its own title, else its summary cut to 90 characters. */
export function highlightTitle(highlight, max = 90) {
  const own = String(highlight?.title || "").trim();
  const base = own || splitFirstSentence(highlight?.summary).headline;
  if (base.length <= max) return base;
  const cut = base.slice(0, max - 1);
  const space = cut.lastIndexOf(" ");
  return `${(space > max * 0.6 ? cut.slice(0, space) : cut).replace(/[\s,;:.]+$/, "")}…`;
}

// The most words a highlight's title shows in the hub, as the design
// writes them.
export const TITLE_WORDS = 6;

/** A title cut to TITLE_WORDS words, "…" marking a cut. */
export function shortTitle(text, words = TITLE_WORDS) {
  const all = String(text || "")
    .trim()
    .split(/\s+/)
    .filter(Boolean);
  if (all.length <= words) return all.join(" ");
  const kept = all
    .slice(0, words)
    .join(" ")
    .replace(/[\s,;:.]+$/, "");
  return `${kept}…`;
}

/**
 * The highlights to show, each quote (or, without one, each title) once:
 * a highlight that repeats another word for word adds nothing.
 */
export function distinctHighlights(highlights, quoteOf = () => "") {
  const seen = new Set();
  return (highlights || []).filter((highlight) => {
    const key = String(quoteOf(highlight) || highlightTitle(highlight))
      .trim()
      .toLowerCase()
      .replace(/\s+/g, " ");
    if (!key) return true;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

// More citations than this on one finding fold into a "+N".
export const MAX_FINDING_REFS = 4;

/**
 * Which citations of a finding stay visible. Refs count in reading order
 * (headline, detail, the refs that trail the detail, action), each number
 * once; past `max` the rest fold into one "+N" placed where the first
 * hidden ref would have been.
 *   -> {hidden: Set<n>, more: [n, ...], at: "headline" | "detail" |
 *       "trailing" | "action" | null}
 */
export function citationBudget(
  finding,
  isKnown = () => true,
  max = MAX_FINDING_REFS,
) {
  const shown = new Set();
  const hidden = new Set();
  let at = null;
  const visit = (place, refs) =>
    refs.forEach((n) => {
      if (shown.has(n) || hidden.has(n) || !isKnown(n)) return;
      if (shown.size < max) shown.add(n);
      else {
        hidden.add(n);
        at = at || place;
      }
    });
  const inText = (text) =>
    [...String(text || "").matchAll(/#(\d+)/g)].map((m) => Number(m[1]));
  visit("headline", inText(finding?.headline));
  visit("detail", inText(finding?.detail));
  visit("trailing", finding?.trailingRefs || []);
  visit("action", inText(finding?.action));
  return { hidden, more: [...hidden], at };
}

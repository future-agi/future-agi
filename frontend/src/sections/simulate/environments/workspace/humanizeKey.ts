/**
 * Humanizes raw internal identifiers when displayed in user-facing UI copy:
 * - `evidence-<hex>` -> `"Imported scenario"`
 * - `SYSTEM_PROMPT` (ALL_CAPS_SNAKE) -> `"System prompt"`
 * - `looked_up`, `conversation_coherence` (snake_case) -> `"Looked up"`, `"Conversation coherence"`
 * - `read_only (Order-lookup worker)` -> `"Read only (Order-lookup worker)"`
 *
 * Human-written titles and normal sentences pass through unchanged.
 */

const EVIDENCE_KEY_RE = /^evidence-[0-9a-f]{6,}$/i;
const INLINE_EVIDENCE_KEY_RE = /\bevidence-[0-9a-f]{6,}\b/gi;
const SNAKE_IDENTIFIER_RE = /^[a-z][a-z0-9]*(?:_[a-z0-9]+)+$/;
const ALL_CAPS_SNAKE_RE = /^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$/;
const INLINE_ALL_CAPS_SNAKE_RE = /\b([A-Z]{2,}(?:_[A-Z0-9]{2,})+)\b/g;

function wordsToSentenceCase(raw: string): string {
  const words = raw.replace(/_+/g, " ").trim().toLowerCase();
  if (!words) return raw;
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/**
 * Humanizes a single identifier (sub-goal key, eval key, scenario key, or
 * worker-qualified sub-goal like `read_only (Order-lookup worker)`).
 */
export function humanizeIdentifier(value: unknown): string {
  if (typeof value !== "string") return value == null ? "" : String(value);
  const trimmed = value.trim();
  if (!trimmed) return "";

  if (EVIDENCE_KEY_RE.test(trimmed)) {
    return "Imported scenario";
  }

  // Handle worker-qualified sub-goal labels like `read_only (Order-lookup worker)`
  const parenMatch = /^([^\s(]+)\s*(\(.+\))$/.exec(trimmed);
  if (parenMatch) {
    const head = parenMatch[1];
    const tail = parenMatch[2];
    if (
      SNAKE_IDENTIFIER_RE.test(head) ||
      ALL_CAPS_SNAKE_RE.test(head) ||
      EVIDENCE_KEY_RE.test(head)
    ) {
      return `${humanizeIdentifier(head)} ${tail}`;
    }
    return trimmed;
  }

  if (SNAKE_IDENTIFIER_RE.test(trimmed) || ALL_CAPS_SNAKE_RE.test(trimmed)) {
    return wordsToSentenceCase(trimmed);
  }

  return trimmed;
}

/**
 * Cleans embedded raw tokens (`SYSTEM_PROMPT`, `evidence-<hex>`) inside a
 * prose sentence without disturbing normal mixed-case text or file paths.
 */
export function humanizeUiCopy(value: unknown): string {
  if (typeof value !== "string") return value == null ? "" : String(value);
  if (!value) return "";

  let out = value.replace(INLINE_EVIDENCE_KEY_RE, "imported scenario");
  out = out.replace(INLINE_ALL_CAPS_SNAKE_RE, (match, _g1, offset: number) => {
    // Preserve code/file tokens adjacent to `/`, `.`, or `` ` `` (e.g. SYSTEM_PROMPT.md).
    const prev = offset > 0 ? out[offset - 1] : "";
    const next = out[offset + match.length] || "";
    if (prev === "/" || prev === "." || prev === "`" || next === ".") {
      return match;
    }
    const words = match.replace(/_+/g, " ").toLowerCase();
    return offset === 0
      ? words.charAt(0).toUpperCase() + words.slice(1)
      : words;
  });
  return out;
}

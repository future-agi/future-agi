/**
 * Parses and sanitizes transcript message content that may contain raw Python
 * LangChain `repr()` (`HumanMessage(...)`, `AIMessage(...)`, `ToolMessage(...)`,
 * `SystemMessage(...)`, `FunctionMessage(...)`), Python/JSON Anthropic content
 * blocks (`{type: "thinking", thinking: "...", signature: "..."}`), or leaked
 * cryptographic `signature` / `redacted_thinking` blobs.
 *
 * Normal plain-text messages pass through untouched.
 */

export interface SanitizedToolCall {
  name: string;
  arguments?: unknown;
}

export interface SanitizedTranscriptMessage {
  role?: "agent" | "customer" | "tool" | "system";
  text: string;
  thinking?: string;
  toolName?: string;
  toolCalls?: SanitizedToolCall[];
}

export interface SanitizedTranscriptResult {
  handled: boolean;
  messages: SanitizedTranscriptMessage[];
}

const MAX_PARSE_DEPTH = 64;

function isCryptographicSignature(value: unknown): boolean {
  if (typeof value !== "string") return false;
  const trimmed = value.trim();
  // Anthropic thinking signatures and similar opaque blobs are long base64/hex
  // tokens without whitespace; preserve short human strings like "John Doe".
  return trimmed.length >= 60 && !/\s/.test(trimmed);
}

interface PyCallNode {
  __pyCall: string;
  args: unknown[];
  kwargs: Record<string, unknown>;
}

const LANGCHAIN_ROLES: Record<
  string,
  "agent" | "customer" | "tool" | "system"
> = {
  AIMessage: "agent",
  AIMessageChunk: "agent",
  AssistantMessage: "agent",
  HumanMessage: "customer",
  HumanMessageChunk: "customer",
  UserMessage: "customer",
  ToolMessage: "tool",
  ToolMessageChunk: "tool",
  FunctionMessage: "tool",
  SystemMessage: "system",
  SystemMessageChunk: "system",
};

const MESSAGE_REPR_RE =
  /\b(?:AI|Human|Tool|System|Function|Assistant|User)Message(?:Chunk)?\s*\(/;

const BLOCK_OR_SIG_RE =
  /['"]signature['"]\s*:|\bsignature\s*=\s*['"]|['"]type['"]\s*:\s*['"](?:thinking|redacted_thinking|text|tool_use|tool_result)['"]/;

function isPyCall(value: unknown): value is PyCallNode {
  return (
    typeof value === "object" &&
    value !== null &&
    "__pyCall" in value &&
    typeof (value as PyCallNode).__pyCall === "string"
  );
}

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  return (
    typeof value === "object" &&
    value !== null &&
    !Array.isArray(value) &&
    !isPyCall(value)
  );
}

/**
 * Recursive-descent parser for Python literal / repr values (strings, dicts,
 * lists, tuples, booleans, None, numbers, and `ClassName(k=v, ...)` calls).
 * Fails fast without backtracking on non-repr prose.
 */
class PyReprParser {
  private src: string;
  private i = 0;
  private depth = 0;

  constructor(src: string) {
    this.src = src;
  }

  parse(): { ok: true; value: unknown } | { ok: false } {
    this.skipWs();
    const res = this.parseValue();
    if (!res.ok) return { ok: false };
    this.skipWs();
    if (this.i !== this.src.length) return { ok: false };
    return res;
  }

  private skipWs(): void {
    while (this.i < this.src.length && /\s/.test(this.src[this.i])) {
      this.i += 1;
    }
  }

  private parseValue(): { ok: true; value: unknown } | { ok: false } {
    if (this.depth >= MAX_PARSE_DEPTH) return { ok: false };
    this.depth += 1;
    try {
      this.skipWs();
      if (this.i >= this.src.length) return { ok: false };
      const ch = this.src[this.i];
      if (ch === "'" || ch === '"') return this.parseString();
      if (ch === "[") return this.parseSequence("]");
      if (ch === "(") return this.parseSequence(")");
      if (ch === "{") return this.parseDict();
      if (ch === "-" || (ch >= "0" && ch <= "9")) return this.parseNumber();
      if (/[A-Za-z_]/.test(ch)) return this.parseIdentOrCall();
      return { ok: false };
    } finally {
      this.depth -= 1;
    }
  }

  private parseString(): { ok: true; value: string } | { ok: false } {
    const quote = this.src[this.i];
    const triple =
      this.src[this.i + 1] === quote && this.src[this.i + 2] === quote;
    this.i += triple ? 3 : 1;
    let out = "";
    while (this.i < this.src.length) {
      const ch = this.src[this.i];
      if (ch === "\\") {
        if (this.i + 1 >= this.src.length) return { ok: false };
        const next = this.src[this.i + 1];
        if (next === "n") {
          out += "\n";
          this.i += 2;
        } else if (next === "r") {
          out += "\r";
          this.i += 2;
        } else if (next === "t") {
          out += "\t";
          this.i += 2;
        } else if (next === "\\" || next === "'" || next === '"') {
          out += next;
          this.i += 2;
        } else if (next === "U" && this.i + 10 <= this.src.length) {
          const hex = this.src.slice(this.i + 2, this.i + 10);
          const cp = /^[0-9a-fA-F]{8}$/.test(hex) ? parseInt(hex, 16) : NaN;
          if (Number.isFinite(cp) && cp <= 0x10ffff) {
            out += String.fromCodePoint(cp);
            this.i += 10;
          } else {
            out += "\\U";
            this.i += 2;
          }
        } else if (next === "u" && this.i + 6 <= this.src.length) {
          const hex = this.src.slice(this.i + 2, this.i + 6);
          if (/^[0-9a-fA-F]{4}$/.test(hex)) {
            out += String.fromCharCode(parseInt(hex, 16));
            this.i += 6;
          } else {
            out += "\\u";
            this.i += 2;
          }
        } else if (next === "x" && this.i + 4 <= this.src.length) {
          const hex = this.src.slice(this.i + 2, this.i + 4);
          if (/^[0-9a-fA-F]{2}$/.test(hex)) {
            out += String.fromCharCode(parseInt(hex, 16));
            this.i += 4;
          } else {
            out += "\\x";
            this.i += 2;
          }
        } else {
          out += next;
          this.i += 2;
        }
        continue;
      }
      if (triple) {
        if (
          ch === quote &&
          this.src[this.i + 1] === quote &&
          this.src[this.i + 2] === quote
        ) {
          this.i += 3;
          return { ok: true, value: out };
        }
      } else if (ch === quote) {
        this.i += 1;
        return { ok: true, value: out };
      }
      out += ch;
      this.i += 1;
    }
    return { ok: false };
  }

  private parseSequence(
    endChar: "]" | ")",
  ): { ok: true; value: unknown[] } | { ok: false } {
    this.i += 1;
    const items: unknown[] = [];
    this.skipWs();
    if (this.src[this.i] === endChar) {
      this.i += 1;
      return { ok: true, value: items };
    }
    while (this.i < this.src.length) {
      const item = this.parseValue();
      if (!item.ok) return { ok: false };
      items.push(item.value);
      this.skipWs();
      if (this.src[this.i] === ",") {
        this.i += 1;
        this.skipWs();
        if (this.src[this.i] === endChar) {
          this.i += 1;
          return { ok: true, value: items };
        }
      } else if (this.src[this.i] === endChar) {
        this.i += 1;
        return { ok: true, value: items };
      } else {
        return { ok: false };
      }
    }
    return { ok: false };
  }

  private parseDict():
    | { ok: true; value: Record<string, unknown> }
    | { ok: false } {
    this.i += 1;
    const obj: Record<string, unknown> = {};
    this.skipWs();
    if (this.src[this.i] === "}") {
      this.i += 1;
      return { ok: true, value: obj };
    }
    while (this.i < this.src.length) {
      const key = this.parseValue();
      if (!key.ok) return { ok: false };
      this.skipWs();
      if (this.src[this.i] !== ":") return { ok: false };
      this.i += 1;
      const val = this.parseValue();
      if (!val.ok) return { ok: false };
      obj[String(key.value)] = val.value;
      this.skipWs();
      if (this.src[this.i] === ",") {
        this.i += 1;
        this.skipWs();
        if (this.src[this.i] === "}") {
          this.i += 1;
          return { ok: true, value: obj };
        }
      } else if (this.src[this.i] === "}") {
        this.i += 1;
        return { ok: true, value: obj };
      } else {
        return { ok: false };
      }
    }
    return { ok: false };
  }

  private parseNumber(): { ok: true; value: number } | { ok: false } {
    const start = this.i;
    if (this.src[this.i] === "-") this.i += 1;
    while (this.i < this.src.length && /[0-9]/.test(this.src[this.i])) {
      this.i += 1;
    }
    if (this.src[this.i] === ".") {
      this.i += 1;
      while (this.i < this.src.length && /[0-9]/.test(this.src[this.i])) {
        this.i += 1;
      }
    }
    if (this.src[this.i] === "e" || this.src[this.i] === "E") {
      this.i += 1;
      if (this.src[this.i] === "+" || this.src[this.i] === "-") this.i += 1;
      while (this.i < this.src.length && /[0-9]/.test(this.src[this.i])) {
        this.i += 1;
      }
    }
    const num = Number(this.src.slice(start, this.i));
    return Number.isFinite(num) ? { ok: true, value: num } : { ok: false };
  }

  private parseIdentOrCall(): { ok: true; value: unknown } | { ok: false } {
    const start = this.i;
    while (this.i < this.src.length && /[A-Za-z0-9_.]/.test(this.src[this.i])) {
      this.i += 1;
    }
    const name = this.src.slice(start, this.i);
    // Python byte/raw string prefixes like b'...' or r'...'
    if (
      (name === "b" || name === "r" || name === "u") &&
      (this.src[this.i] === "'" || this.src[this.i] === '"')
    ) {
      return this.parseString();
    }
    if (name === "True" || name === "true") return { ok: true, value: true };
    if (name === "False" || name === "false") return { ok: true, value: false };
    if (name === "None" || name === "null") return { ok: true, value: null };
    this.skipWs();
    if (this.src[this.i] !== "(") return { ok: false };
    this.i += 1;
    const args: unknown[] = [];
    const kwargs: Record<string, unknown> = {};
    this.skipWs();
    if (this.src[this.i] === ")") {
      this.i += 1;
      return { ok: true, value: { __pyCall: name, args, kwargs } };
    }
    while (this.i < this.src.length) {
      this.skipWs();
      const saved = this.i;
      let isKwarg = false;
      let kwName = "";
      if (/[A-Za-z_]/.test(this.src[this.i] || "")) {
        while (
          this.i < this.src.length &&
          /[A-Za-z0-9_]/.test(this.src[this.i])
        ) {
          this.i += 1;
        }
        kwName = this.src.slice(saved, this.i);
        this.skipWs();
        if (this.src[this.i] === "=" && this.src[this.i + 1] !== "=") {
          this.i += 1;
          isKwarg = true;
        } else {
          this.i = saved;
        }
      }
      const val = this.parseValue();
      if (!val.ok) return { ok: false };
      if (isKwarg) kwargs[kwName] = val.value;
      else args.push(val.value);
      this.skipWs();
      if (this.src[this.i] === ",") {
        this.i += 1;
        this.skipWs();
        if (this.src[this.i] === ")") {
          this.i += 1;
          return { ok: true, value: { __pyCall: name, args, kwargs } };
        }
      } else if (this.src[this.i] === ")") {
        this.i += 1;
        return { ok: true, value: { __pyCall: name, args, kwargs } };
      } else {
        return { ok: false };
      }
    }
    return { ok: false };
  }
}

function tryParseStructured(
  text: string,
): { ok: true; value: unknown } | { ok: false } {
  const trimmed = text.trim();
  if (!trimmed) return { ok: false };
  const first = trimmed[0];
  if (first === "[" || first === "{") {
    try {
      return { ok: true, value: JSON.parse(trimmed) };
    } catch {
      // Fall through to Python repr parser.
    }
  }
  if (first === "[" || first === "{" || MESSAGE_REPR_RE.test(trimmed)) {
    try {
      return new PyReprParser(trimmed).parse();
    } catch {
      return { ok: false };
    }
  }
  return { ok: false };
}

function stripSecretsDeep(value: unknown, depth = 0): unknown {
  if (depth > MAX_PARSE_DEPTH) return value;
  if (value == null || typeof value !== "object") return value;
  if (Array.isArray(value)) {
    return value
      .filter((item) => {
        if (!isPlainRecord(item)) return true;
        return item.type !== "redacted_thinking";
      })
      .map((item) => stripSecretsDeep(item, depth + 1));
  }
  if (isPyCall(value)) {
    const cleanKwargs: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(value.kwargs)) {
      if (k === "signature" && isCryptographicSignature(v)) continue;
      cleanKwargs[k] = stripSecretsDeep(v, depth + 1);
    }
    return {
      __pyCall: value.__pyCall,
      args: value.args.map((arg) => stripSecretsDeep(arg, depth + 1)),
      kwargs: cleanKwargs,
    };
  }
  const record = value as Record<string, unknown>;
  const isThinkingBlock =
    record.type === "thinking" ||
    record.type === "redacted_thinking" ||
    typeof record.thinking === "string";
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(record)) {
    if (k === "signature" && (isThinkingBlock || isCryptographicSignature(v))) {
      continue;
    }
    out[k] = stripSecretsDeep(v, depth + 1);
  }
  return out;
}

function extractToolCalls(raw: unknown): SanitizedToolCall[] {
  if (!Array.isArray(raw)) return [];
  const calls: SanitizedToolCall[] = [];
  for (const item of raw) {
    if (!isPlainRecord(item)) continue;
    const fn = isPlainRecord(item.function) ? item.function : null;
    const name = String(fn?.name ?? item.name ?? "").trim();
    if (!name) continue;
    const args = fn?.arguments ?? item.args ?? item.arguments ?? item.input;
    calls.push({
      name,
      ...(args !== undefined ? { arguments: stripSecretsDeep(args) } : {}),
    });
  }
  return calls;
}

function extractBlocks(content: unknown): {
  textParts: string[];
  thinkingParts: string[];
  toolCalls: SanitizedToolCall[];
} {
  const textParts: string[] = [];
  const thinkingParts: string[] = [];
  const toolCalls: SanitizedToolCall[] = [];

  const visit = (item: unknown, depth = 0): void => {
    if (depth > MAX_PARSE_DEPTH || item == null) return;
    if (typeof item === "string") {
      const cleaned = stripLeakedSignatures(item).trim();
      if (cleaned) textParts.push(cleaned);
      return;
    }
    if (Array.isArray(item)) {
      item.forEach((child) => visit(child, depth + 1));
      return;
    }
    if (isPlainRecord(item)) {
      const blockType = typeof item.type === "string" ? item.type : "";
      if (blockType === "redacted_thinking") {
        // Opaque encrypted reasoning payload — never render raw ciphertext.
        return;
      }
      if (blockType === "thinking" || typeof item.thinking === "string") {
        const thought = String(item.thinking ?? item.text ?? "").trim();
        if (thought) thinkingParts.push(thought);
        return;
      }
      if (blockType === "tool_use") {
        const name = String(item.name ?? "").trim();
        if (name) {
          toolCalls.push({
            name,
            ...(item.input !== undefined
              ? { arguments: stripSecretsDeep(item.input) }
              : {}),
          });
        }
        return;
      }
      if (Array.isArray(item.tool_calls)) {
        toolCalls.push(...extractToolCalls(item.tool_calls));
        if ("content" in item) {
          visit(item.content, depth + 1);
        }
        return;
      }
      if (
        typeof item.text === "string" &&
        (blockType === "text" || !blockType)
      ) {
        visit(item.text, depth + 1);
        return;
      }
      if ("content" in item) {
        visit(item.content, depth + 1);
        return;
      }
      if (blockType) {
        // Skip typed non-text blocks (e.g. image_url, input_audio) rather than
        // stringifying raw JSON into chat bubbles.
        return;
      }
      const cleaned = stripSecretsDeep(item);
      const serialized = JSON.stringify(cleaned);
      if (serialized && serialized !== "{}") textParts.push(serialized);
      return;
    }
    textParts.push(String(item));
  };

  visit(content);
  return { textParts, thinkingParts, toolCalls };
}

function messageFromPyCall(
  node: PyCallNode,
): SanitizedTranscriptMessage | null {
  const shortName = node.__pyCall.split(".").pop() || node.__pyCall;
  const role = LANGCHAIN_ROLES[shortName];
  if (!role) return null;

  const rawContent =
    "content" in node.kwargs ? node.kwargs.content : node.args[0];
  const toolName =
    typeof node.kwargs.name === "string" ? node.kwargs.name.trim() : undefined;

  // Content itself may be a stringified Python/JSON block list.
  let contentToRead = rawContent;
  if (typeof rawContent === "string") {
    const nested = tryParseStructured(rawContent);
    if (
      nested.ok &&
      (Array.isArray(nested.value) || isPlainRecord(nested.value))
    ) {
      // Keep plain JSON tool outputs readable unless they are Anthropic content blocks.
      const isAnthropicList =
        Array.isArray(nested.value) &&
        nested.value.some(
          (entry) =>
            isPlainRecord(entry) &&
            typeof entry.type === "string" &&
            ["thinking", "redacted_thinking", "text", "tool_use"].includes(
              entry.type,
            ),
        );
      if (isAnthropicList) {
        contentToRead = nested.value;
      } else {
        contentToRead = JSON.stringify(stripSecretsDeep(nested.value));
      }
    }
  }

  const { textParts, thinkingParts, toolCalls } = extractBlocks(contentToRead);
  const kwToolCalls = extractToolCalls(node.kwargs.tool_calls);
  const allToolCalls = [...toolCalls, ...kwToolCalls];

  const text = textParts.join("\n").trim();
  const thinking = thinkingParts.join("\n\n").trim() || undefined;

  return {
    role,
    text,
    ...(thinking ? { thinking } : {}),
    ...(toolName ? { toolName } : {}),
    ...(allToolCalls.length ? { toolCalls: allToolCalls } : {}),
  };
}

/**
 * Fallback scrubber for truncated or malformed Python/JSON strings that could
 * not be fully parsed: removes `'signature': '...'` / `"signature": "..."` /
 * `signature='...'` blobs (including unterminated truncated blobs at EOF).
 */
export function stripLeakedSignatures(text: string): string {
  if (!text || !BLOCK_OR_SIG_RE.test(text)) return text;

  let out = text;
  // Disjoint escape/char class avoids quadratic backtracking on runs of `\`.
  // Remove quoted `'signature': '...'` / `"signature": "..."` cryptographic blobs
  // (including unterminated truncated blobs reaching EOF).
  out = out.replace(
    /(?:,\s*)?(['"])signature\1\s*:\s*(['"])((?:\\[\s\S]|(?!\2)[^\\])*)(?:\2|$)\s*,?/g,
    (match, _kQuote, _vQuote, val: string) => {
      if (!isCryptographicSignature(val)) return match;
      const hasLeading = match.trimStart().startsWith(",");
      const hasTrailing = match.trimEnd().endsWith(",");
      return hasLeading && hasTrailing ? ", " : "";
    },
  );
  // Remove Python kwarg `signature='...'` / `signature="..."` cryptographic blobs.
  out = out.replace(
    /(?:,\s*)?\bsignature\s*=\s*(['"])((?:\\[\s\S]|(?!\1)[^\\])*)(?:\1|$)\s*,?/g,
    (match, _quote, val: string) => {
      if (!isCryptographicSignature(val)) return match;
      const hasLeading = match.trimStart().startsWith(",");
      const hasTrailing = match.trimEnd().endsWith(",");
      return hasLeading && hasTrailing ? ", " : "";
    },
  );
  // Clean up any empty braces or dangling commas left behind.
  out = out
    .replace(/\{\s*,/g, "{")
    .replace(/,\s*\}/g, "}")
    .trim();
  return out;
}

function extractOneTruncatedMessageRepr(
  segment: string,
  className: string,
): SanitizedTranscriptMessage | null {
  const role = LANGCHAIN_ROLES[className];
  if (!role) return null;

  const scrubbed = stripLeakedSignatures(segment);
  const nameMatch = /\bname\s*=\s*(['"])((?:\\[\s\S]|(?!\1)[^\\])*)\1/.exec(
    scrubbed,
  );
  const toolName = nameMatch?.[2];

  const contentMatch = /\bcontent\s*=\s*/.exec(scrubbed);
  if (contentMatch) {
    const startIdx = contentMatch.index + contentMatch[0].length;
    const sub = scrubbed.slice(startIdx);
    const quote = sub[0];
    if (quote === "'" || quote === '"') {
      let i = 1;
      let val = "";
      while (i < sub.length) {
        if (sub[i] === "\\" && i + 1 < sub.length) {
          const n = sub[i + 1];
          val += n === "n" ? "\n" : n === "t" ? "\t" : n === "r" ? "\r" : n;
          i += 2;
          continue;
        }
        if (sub[i] === quote) break;
        val += sub[i];
        i += 1;
      }
      return {
        role,
        text: stripLeakedSignatures(val).trim(),
        ...(toolName ? { toolName } : {}),
      };
    }
    // Extract `'text': '...'` and `'thinking': '...'` from a truncated block list
    // using disjoint character classes (linear-time, ReDoS-safe).
    const texts: string[] = [];
    const thoughts: string[] = [];
    const textRe = /(['"])text\1\s*:\s*(['"])((?:\\[\s\S]|(?!\2)[^\\])*)\2/g;
    let m: RegExpExecArray | null;
    while ((m = textRe.exec(sub)) !== null) {
      texts.push(
        m[3].replace(/\\n/g, "\n").replace(/\\'/g, "'").replace(/\\"/g, '"'),
      );
    }
    const thinkRe =
      /(['"])thinking\1\s*:\s*(['"])((?:\\[\s\S]|(?!\2)[^\\])*)\2/g;
    while ((m = thinkRe.exec(sub)) !== null) {
      thoughts.push(
        m[3].replace(/\\n/g, "\n").replace(/\\'/g, "'").replace(/\\"/g, '"'),
      );
    }
    if (texts.length || thoughts.length) {
      return {
        role,
        text: texts.join("\n").trim(),
        ...(thoughts.length ? { thinking: thoughts.join("\n\n").trim() } : {}),
        ...(toolName ? { toolName } : {}),
      };
    }
    if (/\bredacted_thinking\b/.test(sub)) {
      return { role, text: "", ...(toolName ? { toolName } : {}) };
    }
  }

  return {
    role,
    text: scrubbed,
    ...(toolName ? { toolName } : {}),
  };
}

/**
 * Fallback extractor for truncated LangChain `AIMessage(...)` / `ToolMessage(...)`
 * lists or messages where the closing `)` was cut off by server truncation.
 */
function sanitizeTruncatedMessageReprs(
  raw: string,
): SanitizedTranscriptMessage[] | null {
  if (
    !/^\s*\[?\s*(?:AI|Human|Tool|System|Function|Assistant|User)Message(?:Chunk)?\s*\(/.test(
      raw,
    )
  ) {
    return null;
  }
  const msgRe =
    /\b((?:AI|Human|Tool|System|Function|Assistant|User)Message(?:Chunk)?)\s*\(/g;
  const starts: { index: number; className: string }[] = [];
  let match: RegExpExecArray | null;
  while ((match = msgRe.exec(raw)) !== null) {
    starts.push({ index: match.index, className: match[1] });
  }
  if (starts.length === 0) return null;

  const out: SanitizedTranscriptMessage[] = [];
  for (let idx = 0; idx < starts.length; idx += 1) {
    const start = starts[idx];
    const end = idx + 1 < starts.length ? starts[idx + 1].index : raw.length;
    const msg = extractOneTruncatedMessageRepr(
      raw.slice(start.index, end),
      start.className,
    );
    if (msg && (msg.text || msg.thinking || msg.toolCalls?.length)) {
      out.push(msg);
    }
  }
  return out;
}

function hasVisibleContent(msg: SanitizedTranscriptMessage): boolean {
  return Boolean(
    msg.text.trim() ||
      msg.thinking?.trim() ||
      (msg.toolCalls && msg.toolCalls.length > 0),
  );
}

function isWrapperRecord(item: Record<string, unknown>): boolean {
  const blockType = typeof item.type === "string" ? item.type : "";
  if (
    blockType === "thinking" ||
    blockType === "redacted_thinking" ||
    blockType === "tool_use" ||
    typeof item.thinking === "string"
  ) {
    return false;
  }
  return (
    "content" in item ||
    Array.isArray(item.tool_calls) ||
    (typeof item.text === "string" && (blockType === "text" || !blockType))
  );
}

function sanitizeStructuredValue(
  value: unknown,
  depth: number,
): SanitizedTranscriptResult {
  if (value == null || depth > MAX_PARSE_DEPTH) {
    return { handled: false, messages: [] };
  }

  if (Array.isArray(value)) {
    if (value.length === 0) return { handled: false, messages: [] };

    const out: SanitizedTranscriptMessage[] = [];
    const textParts: string[] = [];
    const thinkingParts: string[] = [];
    const toolCalls: SanitizedToolCall[] = [];

    const flushParts = (): void => {
      const text = textParts.join("\n").trim();
      const thinking = thinkingParts.join("\n\n").trim() || undefined;
      if (text || thinking || toolCalls.length > 0) {
        out.push({
          text,
          ...(thinking ? { thinking } : {}),
          ...(toolCalls.length ? { toolCalls: [...toolCalls] } : {}),
        });
      }
      textParts.length = 0;
      thinkingParts.length = 0;
      toolCalls.length = 0;
    };

    const appendMessages = (msgs: SanitizedTranscriptMessage[]): void => {
      for (const msg of msgs) {
        if (!hasVisibleContent(msg)) continue;
        if (msg.role || msg.toolName) {
          flushParts();
          out.push(msg);
        } else {
          const trimmedText = msg.text.trim();
          if (trimmedText) textParts.push(trimmedText);
          const trimmedThinking = msg.thinking?.trim();
          if (trimmedThinking) thinkingParts.push(trimmedThinking);
          if (msg.toolCalls?.length) toolCalls.push(...msg.toolCalls);
        }
      }
    };

    for (const child of value) {
      if (child == null) continue;
      if (isPyCall(child)) {
        const msg = messageFromPyCall(child);
        if (msg && hasVisibleContent(msg)) {
          flushParts();
          out.push(msg);
        }
        continue;
      }
      if (typeof child === "string") {
        const res = sanitizeTranscriptDetailed(child, depth + 1);
        appendMessages(res.messages);
        continue;
      }
      if (Array.isArray(child) || isPlainRecord(child)) {
        const res = sanitizeStructuredValue(child, depth + 1);
        appendMessages(res.messages);
        continue;
      }
      const str = String(child).trim();
      if (str) textParts.push(str);
    }

    flushParts();
    return { handled: true, messages: out };
  }

  if (isPyCall(value)) {
    const msg = messageFromPyCall(value);
    if (!msg) return { handled: false, messages: [] };
    return {
      handled: true,
      messages: hasVisibleContent(msg) ? [msg] : [],
    };
  }

  if (isPlainRecord(value) && isWrapperRecord(value)) {
    const inner = "content" in value ? value.content : value.text;
    const extraTools = extractToolCalls(value.tool_calls);

    // Preserve plain JSON tool payloads inside `{ role: "tool", content: "..." }`
    // unless the inner string is a LangChain repr or Anthropic block list.
    if (value.role === "tool" && typeof inner === "string") {
      const innerParsed = tryParseStructured(inner);
      if (
        innerParsed.ok &&
        isPlainRecord(innerParsed.value) &&
        !(
          typeof innerParsed.value.type === "string" &&
          ["thinking", "redacted_thinking", "tool_use"].includes(
            innerParsed.value.type,
          )
        )
      ) {
        const serialized = JSON.stringify(stripSecretsDeep(innerParsed.value));
        const messages: SanitizedTranscriptMessage[] = [];
        if (serialized || extraTools.length) {
          messages.push({
            text: serialized || "",
            ...(extraTools.length ? { toolCalls: extraTools } : {}),
          });
        }
        return { handled: true, messages };
      }
    }

    const innerRes = sanitizeTranscriptDetailed(inner, depth + 1);
    const msgs = innerRes.messages.filter(hasVisibleContent);
    if (extraTools.length > 0) {
      if (msgs.length > 0) {
        const lastIdx = msgs.length - 1;
        msgs[lastIdx] = {
          ...msgs[lastIdx],
          toolCalls: [...(msgs[lastIdx].toolCalls || []), ...extraTools],
        };
      } else {
        msgs.push({ text: "", toolCalls: extraTools });
      }
    }
    return { handled: true, messages: msgs };
  }

  const { textParts, thinkingParts, toolCalls } = extractBlocks(value);
  const text = textParts.join("\n").trim();
  const thinking = thinkingParts.join("\n\n").trim() || undefined;
  if (!text && !thinking && !toolCalls.length) {
    return { handled: true, messages: [] };
  }
  return {
    handled: true,
    messages: [
      {
        text,
        ...(thinking ? { thinking } : {}),
        ...(toolCalls.length ? { toolCalls } : {}),
      },
    ],
  };
}

/**
 * Sanitizes raw transcript `content` and reports whether structured Python repr
 * or Anthropic content blocks were recognized (`handled: true`), so callers
 * never fall back to leaking raw ciphertext when all blocks were redacted.
 */
export function sanitizeTranscriptDetailed(
  content: unknown,
  depth = 0,
): SanitizedTranscriptResult {
  if (content == null || depth > MAX_PARSE_DEPTH) {
    return { handled: false, messages: [] };
  }

  // 1. Already structured JS array/object (e.g. hosted-chat wrappers,
  //    OpenAI / Anthropic content blocks, or primitives)
  if (typeof content !== "string") {
    return sanitizeStructuredValue(content, depth);
  }

  // Fast path for normal human-readable strings without repr or signature noise.
  if (!MESSAGE_REPR_RE.test(content) && !BLOCK_OR_SIG_RE.test(content)) {
    return { handled: false, messages: [{ text: content }] };
  }

  const parsed = tryParseStructured(content);
  if (parsed.ok) {
    const val = parsed.value;
    if (isPyCall(val)) {
      const msg = messageFromPyCall(val);
      if (msg) {
        return {
          handled: true,
          messages: hasVisibleContent(msg) ? [msg] : [],
        };
      }
    } else if (Array.isArray(val) || isPlainRecord(val)) {
      return sanitizeStructuredValue(val, depth + 1);
    }
  }

  // Fallback for truncated Python message reprs.
  const truncated = sanitizeTruncatedMessageReprs(content);
  if (truncated !== null) {
    return { handled: true, messages: truncated };
  }

  const scrubbed = stripLeakedSignatures(content);
  return {
    handled: scrubbed !== content,
    messages: scrubbed ? [{ text: scrubbed }] : [],
  };
}

/**
 * Sanitizes raw transcript `content` (string, array of content blocks, or object)
 * into one or more clean display messages with cryptographic `signature` blobs
 * removed and Python `repr()` unpacked.
 */
export function sanitizeTranscriptContent(
  content: unknown,
): SanitizedTranscriptMessage[] {
  return sanitizeTranscriptDetailed(content).messages;
}

/**
 * Sanitizes a tool call argument or result payload for display (strips
 * Anthropic signatures and unwraps raw `ToolMessage(...)` reprs).
 */
export function sanitizeToolPayload(value: unknown): string {
  if (value == null) return "";
  if (typeof value === "string") {
    const msgs = sanitizeTranscriptContent(value);
    if (msgs.length === 1 && !msgs[0].thinking && !msgs[0].toolCalls?.length) {
      return msgs[0].text;
    }
    if (msgs.length > 0) {
      return msgs
        .map((m) => (m.toolName ? `${m.toolName}: ${m.text}` : m.text))
        .filter(Boolean)
        .join("\n");
    }
    return stripLeakedSignatures(value);
  }
  return JSON.stringify(stripSecretsDeep(value));
}

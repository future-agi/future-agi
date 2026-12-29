/**
 * Detects and unwraps raw Python string-concatenation expressions that static
 * code reading may leave in extracted agent prompts (for example:
 * `"You are a specialist.\n" + _load_skill("refund-policy") + "\nRules."`).
 *
 * Intentionally conservative: normal prose, markdown, JSON, or code embedded in
 * prose fails strict Python expression parsing and is returned untouched.
 */

const SKILL_LOADER_RE = /(?:^|_)load_skills?$/i;

interface Token {
  type: "string" | "ident" | "number" | "punct";
  value: string;
  raw?: string;
  hadEscape?: boolean;
  isTriple?: boolean;
  hasPrefix?: boolean;
}

interface PromptPart {
  kind: "literal" | "dynamic";
  text: string;
}

type ExprNode =
  | {
      kind: "literal";
      text: string;
      tokenCount: number;
      hadEscape: boolean;
      isTriple: boolean;
      hasPrefix: boolean;
    }
  | {
      kind: "concat";
      parts: PromptPart[];
      hasLiteral: boolean;
      hasSkillLoader: boolean;
    }
  | { kind: "dynamic"; text: string; isSkillLoader: boolean }
  | { kind: "other" };

const ESCAPE_MAP: Record<string, string> = {
  "\\": "\\",
  "'": "'",
  '"': '"',
  a: "\x07",
  b: "\b",
  f: "\f",
  n: "\n",
  r: "\r",
  t: "\t",
  v: "\v",
};

function decodePythonString(
  rawBody: string,
  isRaw: boolean,
): { value: string; hadEscape: boolean } | null {
  if (isRaw) {
    return { value: rawBody, hadEscape: false };
  }
  let out = "";
  let hadEscape = false;
  for (let i = 0; i < rawBody.length; i += 1) {
    const ch = rawBody[i];
    if (ch !== "\\") {
      out += ch;
      continue;
    }
    if (i + 1 >= rawBody.length) return null;
    const next = rawBody[i + 1];
    if (next === "\n") {
      hadEscape = true;
      i += 1;
      continue;
    }
    if (next === "\r" && rawBody[i + 2] === "\n") {
      hadEscape = true;
      i += 2;
      continue;
    }
    if (Object.prototype.hasOwnProperty.call(ESCAPE_MAP, next)) {
      out += ESCAPE_MAP[next];
      hadEscape = true;
      i += 1;
      continue;
    }
    if (next === "x") {
      const hex = rawBody.slice(i + 2, i + 4);
      if (!/^[0-9a-fA-F]{2}$/.test(hex)) return null;
      out += String.fromCharCode(parseInt(hex, 16));
      hadEscape = true;
      i += 3;
      continue;
    }
    if (next === "u") {
      const hex = rawBody.slice(i + 2, i + 6);
      if (!/^[0-9a-fA-F]{4}$/.test(hex)) return null;
      out += String.fromCharCode(parseInt(hex, 16));
      hadEscape = true;
      i += 5;
      continue;
    }
    if (next === "U") {
      const hex = rawBody.slice(i + 2, i + 10);
      if (!/^[0-9a-fA-F]{8}$/.test(hex)) return null;
      const cp = parseInt(hex, 16);
      if (cp > 0x10ffff) return null;
      out += String.fromCodePoint(cp);
      hadEscape = true;
      i += 9;
      continue;
    }
    if (next >= "0" && next <= "7") {
      let oct = next;
      if (rawBody[i + 2] >= "0" && rawBody[i + 2] <= "7") {
        oct += rawBody[i + 2];
        if (rawBody[i + 3] >= "0" && rawBody[i + 3] <= "7") {
          oct += rawBody[i + 3];
        }
      }
      out += String.fromCharCode(parseInt(oct, 8) & 0xff);
      hadEscape = true;
      i += oct.length;
      continue;
    }
    // Python preserves unrecognized backslash escapes verbatim.
    out += `\\${next}`;
    i += 1;
  }
  return { value: out, hadEscape };
}

function unescapeFStringBraces(text: string): string {
  return text.replace(/\{\{/g, "{").replace(/\}\}/g, "}");
}

function isIdentStart(ch: string): boolean {
  return (
    (ch >= "a" && ch <= "z") ||
    (ch >= "A" && ch <= "Z") ||
    ch === "_"
  );
}

function isIdentPart(ch: string): boolean {
  return isIdentStart(ch) || (ch >= "0" && ch <= "9");
}

function couldBePythonStringExpression(trimmed: string): boolean {
  if (!trimmed) return false;
  const first = trimmed[0];
  if (first === '"' || first === "'" || first === "(") return true;
  if (!isIdentStart(first)) return false;

  let i = 1;
  while (i < trimmed.length && isIdentPart(trimmed[i])) i += 1;
  const prefix = trimmed.slice(0, i);
  const next = trimmed[i];
  if (
    (next === '"' || next === "'") &&
    /^(?:r|u|f|fr|rf)$/i.test(prefix)
  ) {
    return true;
  }
  let j = i;
  while (j < trimmed.length && /\s/.test(trimmed[j])) j += 1;
  const op = trimmed[j];
  return op === "+" || op === "(" || op === "." || op === "[";
}

function tokenizePythonExpr(source: string): Token[] | null {
  const tokens: Token[] = [];
  let i = 0;

  while (i < source.length) {
    const ch = source[i];

    // Whitespace
    if (ch === " " || ch === "\t" || ch === "\n" || ch === "\r") {
      i += 1;
      continue;
    }

    // Backslash line continuation
    if (ch === "\\") {
      if (source[i + 1] === "\n") {
        i += 2;
        continue;
      }
      if (source[i + 1] === "\r" && source[i + 2] === "\n") {
        i += 3;
        continue;
      }
      return null;
    }

    // Python line comment (valid inside multiline parenthesized expressions)
    if (ch === "#") {
      while (i < source.length && source[i] !== "\n") i += 1;
      continue;
    }

    // String prefix + quote, or bare identifier
    let prefix = "";
    if (isIdentStart(ch)) {
      const start = i;
      i += 1;
      while (i < source.length && isIdentPart(source[i])) i += 1;
      const word = source.slice(start, i);
      if (
        (source[i] === '"' || source[i] === "'") &&
        /^(?:r|u|f|fr|rf)$/i.test(word)
      ) {
        prefix = word.toLowerCase();
      } else {
        tokens.push({ type: "ident", value: word });
        continue;
      }
    }

    // String literal
    if (source[i] === '"' || source[i] === "'") {
      const quote = source[i];
      const isTriple =
        source[i + 1] === quote && source[i + 2] === quote;
      const delimLen = isTriple ? 3 : 1;
      const isRaw = prefix.includes("r");
      const isF = prefix.includes("f");
      const start = i;
      i += delimLen;
      const bodyStart = i;
      let closed = false;

      while (i < source.length) {
        const cur = source[i];
        if (cur === "\\") {
          if (i + 1 >= source.length) return null;
          i += 2;
          continue;
        }
        if (!isTriple && (cur === "\n" || cur === "\r")) {
          return null;
        }
        if (isTriple) {
          if (
            cur === quote &&
            source[i + 1] === quote &&
            source[i + 2] === quote
          ) {
            closed = true;
            break;
          }
        } else if (cur === quote) {
          closed = true;
          break;
        }
        i += 1;
      }
      if (!closed) return null;
      const rawBody = source.slice(bodyStart, i);
      i += delimLen;
      const decoded = decodePythonString(rawBody, isRaw);
      if (!decoded) return null;
      const finalValue = isF
        ? unescapeFStringBraces(decoded.value)
        : decoded.value;
      tokens.push({
        type: "string",
        value: finalValue,
        raw: source.slice(start - prefix.length, i),
        hadEscape: decoded.hadEscape || isF,
        isTriple,
        hasPrefix: prefix.length > 0,
      });
      continue;
    }

    // Numeric literal (for call args / indexing)
    if (ch >= "0" && ch <= "9") {
      const start = i;
      while (i < source.length && /[0-9._]/.test(source[i])) i += 1;
      tokens.push({ type: "number", value: source.slice(start, i) });
      continue;
    }

    // Punctuation
    if ("+(),.[]=".includes(ch)) {
      tokens.push({ type: "punct", value: ch });
      i += 1;
      continue;
    }

    return null;
  }

  return tokens;
}

function formatCallPlaceholder(
  calleePath: string[],
  stringArgs: string[],
): { text: string; isSkillLoader: boolean } {
  const leaf = calleePath[calleePath.length - 1] || "expression";
  const isSkillLoader = SKILL_LOADER_RE.test(leaf);
  if (isSkillLoader && stringArgs.length > 0) {
    return {
      text: `[Skill: ${stringArgs.join(", ")}]`,
      isSkillLoader: true,
    };
  }
  const label = calleePath.join(".");
  if (stringArgs.length > 0) {
    return {
      text: `[Dynamic: ${label}(${stringArgs.join(", ")})]`,
      isSkillLoader,
    };
  }
  return {
    text: `[Dynamic: ${label}]`,
    isSkillLoader,
  };
}

function joinParts(parts: PromptPart[]): string {
  let out = "";
  let prevKind: PromptPart["kind"] | null = null;
  for (const part of parts) {
    if (!part.text) continue;
    if (out.length > 0) {
      const needsGap =
        (prevKind === "dynamic" && !/^\s/.test(part.text)) ||
        (part.kind === "dynamic" && !/\s$/.test(out));
      if (needsGap) out += " ";
    }
    out += part.text;
    prevKind = part.kind;
  }
  return out;
}

function partsOf(node: ExprNode): PromptPart[] | null {
  if (node.kind === "literal") {
    return [{ kind: "literal", text: node.text }];
  }
  if (node.kind === "concat") {
    return node.parts;
  }
  if (node.kind === "dynamic") {
    return [{ kind: "dynamic", text: node.text }];
  }
  return null;
}

class PythonPromptParser {
  private static readonly MAX_DEPTH = 64;
  private readonly tokens: Token[];
  private pos = 0;
  private depth = 0;

  constructor(tokens: Token[]) {
    this.tokens = tokens;
  }

  private peek(offset = 0): Token | undefined {
    return this.tokens[this.pos + offset];
  }

  private consume(): Token {
    const tok = this.tokens[this.pos];
    this.pos += 1;
    return tok;
  }

  private matchPunct(value: string): boolean {
    const tok = this.peek();
    if (tok?.type === "punct" && tok.value === value) {
      this.pos += 1;
      return true;
    }
    return false;
  }

  parseAll(): ExprNode | null {
    const expr = this.parseAdd();
    if (!expr || this.pos !== this.tokens.length) return null;
    return expr;
  }

  private parseAdd(): ExprNode | null {
    const first = this.parseTerm();
    if (!first) return null;
    if (!this.matchPunct("+")) return first;

    const firstParts = partsOf(first);
    if (!firstParts) return null;
    const parts: PromptPart[] = [...firstParts];
    let hasLiteral =
      first.kind === "literal" ||
      (first.kind === "concat" && first.hasLiteral);
    let hasSkillLoader =
      (first.kind === "dynamic" && first.isSkillLoader) ||
      (first.kind === "concat" && first.hasSkillLoader);

    do {
      const next = this.parseTerm();
      if (!next) return null;
      const nextParts = partsOf(next);
      if (!nextParts) return null;
      parts.push(...nextParts);
      if (
        next.kind === "literal" ||
        (next.kind === "concat" && next.hasLiteral)
      ) {
        hasLiteral = true;
      }
      if (
        (next.kind === "dynamic" && next.isSkillLoader) ||
        (next.kind === "concat" && next.hasSkillLoader)
      ) {
        hasSkillLoader = true;
      }
    } while (this.matchPunct("+"));

    return { kind: "concat", parts, hasLiteral, hasSkillLoader };
  }

  private parseTerm(): ExprNode | null {
    const tok = this.peek();
    if (!tok) return null;

    if (tok.type === "punct" && tok.value === "(") {
      if (this.depth >= PythonPromptParser.MAX_DEPTH) return null;
      this.consume();
      this.depth += 1;
      const inner = this.parseAdd();
      this.depth -= 1;
      if (!inner || !this.matchPunct(")")) return null;
      return inner;
    }

    if (tok.type === "string") {
      let text = "";
      let count = 0;
      let hadEscape = false;
      let isTriple = false;
      let hasPrefix = false;
      while (this.peek()?.type === "string") {
        const strTok = this.consume();
        text += strTok.value;
        count += 1;
        if (strTok.hadEscape) hadEscape = true;
        if (strTok.isTriple) isTriple = true;
        if (strTok.hasPrefix) hasPrefix = true;
      }
      // Handle "<sep>".join([...]) / "<sep>".join((...))
      if (
        this.peek()?.type === "punct" &&
        this.peek()?.value === "." &&
        this.peek(1)?.type === "ident" &&
        this.peek(1)?.value === "join" &&
        this.peek(2)?.type === "punct" &&
        this.peek(2)?.value === "("
      ) {
        this.pos += 3;
        const joined = this.parseJoinArgs(text);
        if (!joined || !this.matchPunct(")")) return null;
        return joined;
      }
      return {
        kind: "literal",
        text,
        tokenCount: count,
        hadEscape,
        isTriple,
        hasPrefix,
      };
    }

    if (tok.type === "ident") {
      return this.parseRefOrCall();
    }

    if (tok.type === "number") {
      this.consume();
      return { kind: "other" };
    }

    return null;
  }

  private parseJoinArgs(separator: string): ExprNode | null {
    const open = this.peek();
    if (!open || open.type !== "punct" || (open.value !== "[" && open.value !== "(")) {
      return null;
    }
    const close = open.value === "[" ? "]" : ")";
    this.consume();

    const items: ExprNode[] = [];
    let closed = this.matchPunct(close);
    while (!closed && this.pos < this.tokens.length) {
      if (this.matchPunct(close)) {
        closed = true;
        break;
      }
      const item = this.parseAdd();
      if (!item) return null;
      items.push(item);
      if (this.matchPunct(",")) {
        if (this.matchPunct(close)) {
          closed = true;
          break;
        }
        continue;
      }
      if (this.matchPunct(close)) {
        closed = true;
        break;
      }
      return null;
    }
    if (!closed) return null;

    const parts: PromptPart[] = [];
    let hasLiteral = false;
    let hasSkillLoader = false;
    for (let idx = 0; idx < items.length; idx += 1) {
      const item = items[idx];
      const itemParts = partsOf(item);
      if (!itemParts) return null;
      if (idx > 0 && separator) {
        parts.push({ kind: "literal", text: separator });
      }
      parts.push(...itemParts);
      if (
        item.kind === "literal" ||
        (item.kind === "concat" && item.hasLiteral)
      ) {
        hasLiteral = true;
      }
      if (
        (item.kind === "dynamic" && item.isSkillLoader) ||
        (item.kind === "concat" && item.hasSkillLoader)
      ) {
        hasSkillLoader = true;
      }
    }
    return {
      kind: "concat",
      parts,
      hasLiteral: hasLiteral || items.length > 0,
      hasSkillLoader,
    };
  }

  private parseRefOrCall(): ExprNode | null {
    const first = this.consume();
    const path = [first.value];
    let called = false;
    let stringArgs: string[] = [];

    while (this.pos < this.tokens.length) {
      if (this.matchPunct(".")) {
        const attr = this.peek();
        if (attr?.type !== "ident") return null;
        this.consume();
        path.push(attr.value);
        continue;
      }
      if (this.matchPunct("(")) {
        const args = this.parseCallArgs();
        if (!args) return null;
        called = true;
        stringArgs = args;
        continue;
      }
      if (this.matchPunct("[")) {
        const sub = this.parseAdd();
        if (!sub || !this.matchPunct("]")) return null;
        if (sub.kind === "literal") {
          path.push(sub.text);
        }
        continue;
      }
      break;
    }

    if (called) {
      const formatted = formatCallPlaceholder(path, stringArgs);
      return {
        kind: "dynamic",
        text: formatted.text,
        isSkillLoader: formatted.isSkillLoader,
      };
    }
    return {
      kind: "dynamic",
      text: `[Dynamic: ${path.join(".")}]`,
      isSkillLoader: false,
    };
  }

  private parseCallArgs(): string[] | null {
    const stringArgs: string[] = [];
    if (this.matchPunct(")")) return stringArgs;

    while (this.pos < this.tokens.length) {
      if (this.matchPunct(")")) return stringArgs;
      // Optional keyword argument: name=value
      if (
        this.peek()?.type === "ident" &&
        this.peek(1)?.type === "punct" &&
        this.peek(1)?.value === "="
      ) {
        this.pos += 2;
      }
      const arg = this.parseAdd();
      if (!arg) return null;
      if (arg.kind === "literal" && arg.text.trim()) {
        stringArgs.push(arg.text.trim());
      }
      if (this.matchPunct(",")) {
        if (this.matchPunct(")")) return stringArgs;
        continue;
      }
      if (this.matchPunct(")")) return stringArgs;
      return null;
    }
    return null;
  }
}

/**
 * Clean a raw extracted Python string expression into displayable prompt text.
 * Returns null for empty/nullish inputs; returns normal prose untouched.
 */
export function cleanExtractedPrompt(
  value: string | null | undefined,
): string | null {
  if (typeof value !== "string" || !value.trim()) return null;
  const trimmed = value.trim();
  if (!couldBePythonStringExpression(trimmed)) return value;

  const tokens = tokenizePythonExpr(trimmed);
  if (!tokens || tokens.length === 0) return value;

  const hadOuterParens = trimmed.startsWith("(") && trimmed.endsWith(")");
  const ast = new PythonPromptParser(tokens).parseAll();
  if (!ast) return value;

  if (ast.kind === "concat") {
    if (!ast.hasLiteral && !ast.hasSkillLoader) return value;
    const cleaned = joinParts(ast.parts);
    return cleaned.trim() ? cleaned : value;
  }

  if (ast.kind === "literal") {
    const shouldUnwrap =
      hadOuterParens ||
      ast.tokenCount >= 2 ||
      ast.isTriple ||
      ast.hadEscape ||
      ast.hasPrefix;
    if (!shouldUnwrap) return value;
    return ast.text.trim() ? ast.text : value;
  }

  if (ast.kind === "dynamic" && ast.isSkillLoader) {
    return ast.text;
  }

  return value;
}

const MAX_QUERY_BYTES = 8 * 1024;
const MAX_DEPTH = 24;
const NAME = /[_A-Za-z][_0-9A-Za-z]*/y;
const NUMBER =
  /-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?(?![_0-9A-Za-z.])/y;
const STRING =
  // eslint-disable-next-line no-control-regex
  /"(?:[^"\\\r\n\u0000-\u001f]|\\["\\/bfnrt]|\\u[0-9a-fA-F]{4})*"/y;
const IGNORE = /(?:[ \t\r\n,\ufeff]+|#[^\r\n]*)/y;
const PUNCTUATION = "!$():=@[]{|}&}";
const INVALID = Symbol("unsupported GraphQL");
const reject = () => {
  throw INVALID;
};

function matchAt(pattern, text, start) {
  pattern.lastIndex = start;
  return pattern.exec(text)?.[0];
}

function readToken(text, start) {
  const first = text[start];
  if (text.startsWith('"""', start)) {
    let end = start + 3;
    while (end < text.length) {
      if (text.startsWith('\\"""', end)) end += 4;
      else if (text.startsWith('"""', end))
        return { kind: "block string", text: text.slice(start, end + 3) };
      else end += 1;
    }
    return reject();
  }
  if (first === '"') {
    const literal = matchAt(STRING, text, start);
    return literal ? { kind: "string", text: literal } : reject();
  }
  if (text.startsWith("...", start)) return { kind: "...", text: "..." };
  if (PUNCTUATION.includes(first)) return { kind: first, text: first };
  const name = matchAt(NAME, text, start);
  if (name) return { kind: "name", text: name };
  const number = matchAt(NUMBER, text, start);
  return number ? { kind: "scalar", text: number } : reject();
}

function blockStringValue(literal) {
  const lines = literal
    .slice(3, -3)
    .replaceAll('\\"""', '"""')
    .split(/\r\n|[\r\n]/);
  // GraphQL excludes the opening line and blank lines from the common indent.
  const indentOf = (line) => line.match(/^[ \t]*/)[0].length;
  let commonIndent = Infinity;
  for (const line of lines.slice(1)) {
    const indent = indentOf(line);
    if (indent < line.length) commonIndent = Math.min(commonIndent, indent);
  }
  if (Number.isFinite(commonIndent)) {
    for (let index = 1; index < lines.length; index += 1) {
      lines[index] = lines[index].slice(commonIndent);
    }
  }
  let first = 0;
  let end = lines.length;
  while (first < end && indentOf(lines[first]) === lines[first].length)
    first += 1;
  while (end > first && indentOf(lines[end - 1]) === lines[end - 1].length)
    end -= 1;
  return lines.slice(first, end).join("\n");
}

// Parse executable documents only. The result is a display hint, not schema
// validation or an input to the decision. Unsupported syntax keeps the whole
// document in the generic preview. Count root selections across operations
// (each operation counts at least once); nested return fields don't add actions.
export function readGraphql(text, providedVariables) {
  if (
    text.length > MAX_QUERY_BYTES ||
    new TextEncoder().encode(text).length > MAX_QUERY_BYTES
  )
    return { count: null, document: text };

  const operations = [];
  const lineBreaks = [];
  let position = 0;
  let token;
  let complex = false;
  let definedVariables = new Set();
  const peek = () => {
    if (token) return token;
    let ignored = matchAt(IGNORE, text, position);
    while (ignored) {
      position += ignored.length;
      ignored = matchAt(IGNORE, text, position);
    }
    token =
      position < text.length
        ? { ...readToken(text, position), position }
        : { kind: "eof", text: "", position };
    return token;
  };
  const take = () => {
    const current = peek();
    position += current.text.length;
    token = undefined;
    return current;
  };
  const is = (kind) => peek().kind === kind;
  const accept = (kind) => (is(kind) ? take() : undefined);
  const expect = (kind) => accept(kind) || reject();
  const keyword = (word) => {
    if (peek().text !== word) reject();
    take();
  };
  const name = () => expect("name").text;
  const markLine = (indent) => lineBreaks.push([peek().position, indent]);
  const guardDepth = (depth) => {
    if (depth > MAX_DEPTH) reject();
  };

  const value = (depth, constant) => {
    guardDepth(depth);
    if (accept("$")) {
      if (constant) reject();
      const variable = name();
      if (!definedVariables.has(variable) || !providedVariables.has(variable))
        complex = true;
      return { variable };
    }
    if (accept("[")) {
      while (!accept("]")) value(depth + 1, constant);
      return null;
    }
    if (accept("{")) {
      const object = new Map();
      while (!accept("}")) {
        const key = name();
        if (object.has(key)) reject();
        expect(":");
        object.set(key, value(depth + 1, constant));
      }
      return object;
    }
    if (is("string")) return JSON.parse(take().text);
    const block = accept("block string");
    if (block) return blockStringValue(block.text);
    if (accept("scalar") || accept("name")) return null;
    return reject();
  };

  const args = (constant = false) => {
    const items = new Map();
    if (accept("(")) {
      do {
        const key = name();
        if (items.has(key)) reject();
        expect(":");
        items.set(key, value(0, constant));
      } while (!accept(")"));
    }
    return items;
  };
  const directives = (constant = false) => {
    while (accept("@")) {
      // A directive can change which selections run. Don't promise it runs.
      complex = true;
      name();
      args(constant);
    }
  };
  const typeRef = (depth) => {
    guardDepth(depth);
    if (accept("[")) {
      typeRef(depth + 1);
      expect("]");
    } else name();
    accept("!");
  };
  const variables = () => {
    if (!accept("(")) return;
    do {
      expect("$");
      const key = name();
      if (definedVariables.has(key)) reject();
      definedVariables.add(key);
      expect(":");
      typeRef(0);
      if (accept("=")) value(0, true);
      directives(true);
    } while (!accept(")"));
  };
  const selections = (depth, roots) => {
    guardDepth(depth);
    expect("{");
    do {
      markLine(depth + 1);
      const root = {};
      roots?.push(root);
      if (accept("...")) {
        complex = true;
        if (peek().text === "on") {
          keyword("on");
          name();
        } else if (is("name")) {
          name();
          directives();
          continue;
        }
        directives();
        selections(depth + 1);
        continue;
      }
      root.field = name();
      if (accept(":")) {
        complex = true;
        root.field = name();
      }
      root.arguments = args();
      directives();
      if (is("{")) selections(depth + 1);
    } while (!is("}"));
    markLine(depth);
    take();
  };

  let valid = false;
  try {
    while (!is("eof")) {
      if (position > 0) markLine(0);
      definedVariables = new Set();
      if (peek().text === "fragment") {
        complex = true;
        keyword("fragment");
        name();
        keyword("on");
        name();
        directives();
        selections(0);
      } else {
        const kind = is("{") ? "query" : name();
        if (!["mutation", "query", "subscription"].includes(kind)) reject();
        const roots = [];
        operations.push({ kind, roots });
        if (!is("{")) {
          if (is("name")) name();
          variables();
          directives();
        }
        selections(0, roots);
      }
    }
    valid = operations.length > 0;
  } catch (error) {
    if (error !== INVALID) throw error;
  }
  const count = operations.reduce(
    (sum, { roots }) => sum + Math.max(roots.length, 1),
    0,
  );
  const operation = operations[0];
  // Format only selection boundaries. String contents, arguments and comments
  // keep their spelling, and the exact disclosure keeps the original document.
  let document = text;
  if (valid) {
    const lines = [];
    let start = 0;
    let indent = 0;
    for (const [end, nextIndent] of lineBreaks) {
      const line = text.slice(start, end).trimEnd();
      if (line) lines.push(`${"  ".repeat(indent)}${line}`);
      start = end;
      indent = nextIndent;
    }
    lines.push(`${"  ".repeat(indent)}${text.slice(start)}`);
    document = lines.join("\n");
  }
  return {
    count,
    document,
    root:
      valid && !complex && count === 1 && operation.kind === "mutation"
        ? operation.roots[0]
        : undefined,
  };
}

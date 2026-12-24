import { parse } from "acorn";

// Parser for the user-typed `evaluate(...)` signature in code evals.
// Used by the variable-mapping UI so new params surface live as the user types.

const RESERVED_CODE_PARAMS = new Set(["context", "self", "cls"]);

// Depth-aware split on `,` so generics like `Dict[str, int]` and nested
// destructuring patterns survive intact.
const splitTopLevelCommas = (raw) => {
  const parts = [];
  let depth = 0;
  let buf = "";
  for (let i = 0; i < raw.length; i += 1) {
    const ch = raw[i];
    if (ch === "(" || ch === "[" || ch === "{") depth += 1;
    else if (ch === ")" || ch === "]" || ch === "}") depth -= 1;
    if (ch === "," && depth === 0) {
      parts.push(buf);
      buf = "";
    } else {
      buf += ch;
    }
  }
  if (buf.trim()) parts.push(buf);
  return parts;
};

// Pull mappable parameter names out of an `evaluate(...)` signature. Supports:
//   • Python: `def evaluate(input: Any, output: Any, ...)`
//   • JavaScript: `function evaluate({ input, output, ...kwargs })`
export const extractCodeEvaluateParams = (code, language) => {
  if (!code) return [];

  let raw;
  if (!language || language === "python") {
    const m = code.match(/def\s+evaluate\s*\(([\s\S]*?)\)/);
    if (!m) return [];
    // Strip Python line comments (`# ...`) so inline-doc params parse cleanly
    // when the signature spans multiple lines.
    raw = m[1].replace(/#[^\n]*/g, "");
  } else if (language === "javascript") {
    // JS template destructures a single object arg:
    //   function evaluate({ input, output, expected, ...kwargs })
    const m = code.match(/function\s+evaluate\s*\(\s*\{([\s\S]*?)\}\s*\)/);
    if (!m) return [];
    // Strip JS line and block comments inside the destructuring pattern.
    raw = m[1].replace(/\/\*[\s\S]*?\*\//g, "").replace(/\/\/[^\n]*/g, "");
  } else {
    return [];
  }

  const names = [];
  for (const part of splitTopLevelCommas(raw)) {
    const p = part.trim();
    if (!p) continue;
    if (p.startsWith("*") || p.startsWith("...")) continue;
    // Strip type annotation (`: Any`), default value (`= 1`), and destructuring
    // rename (`foo: bar`) — first token before any of `:=` is the bound name.
    const name = p.split(/[:=]/)[0].trim();
    if (!name) continue;
    if (RESERVED_CODE_PARAMS.has(name)) continue;
    names.push(name);
  }
  return names;
};

export const STANDARD_MAPPING_VARS = new Set(["input", "output", "expected"]);

const NO_DEFAULT = Symbol("no-default");
const ESCAPES = { n: "\n", r: "\r", t: "\t", b: "\b", f: "\f", v: "\v" };

// Only int, float, bool and str literals make a parameter static. Anything
// else (no default, None/null, a list, an expression) stays a row variable.
const parseStaticDefault = (raw, isPython) => {
  const text = (raw || "").trim();
  if (text === (isPython ? "True" : "true")) return true;
  if (text === (isPython ? "False" : "false")) return false;
  if (
    text.length >= 2 &&
    text[0] === text[text.length - 1] &&
    (text[0] === '"' || text[0] === "'")
  ) {
    // The value, not its source text: "\n" is one line break.
    return text
      .slice(1, -1)
      .replace(/\\(u[\da-fA-F]{4}|x[\da-fA-F]{2}|[\\'"nrtbfv])/g, (_, c) =>
        c.length > 1
          ? String.fromCharCode(Number.parseInt(c.slice(1), 16))
          : ESCAPES[c] ?? c,
      );
  }
  if (/^-?\d+$/.test(text)) return { int: Number.parseInt(text, 10) };
  if (/^-?\d+(\.\d+)?([eE][-+]?\d+)?$/.test(text)) {
    const n = Number.parseFloat(text);
    return Number.isFinite(n) ? { float: n } : NO_DEFAULT;
  }
  return NO_DEFAULT;
};

const schemaEntryFor = (parsed) => {
  if (typeof parsed === "boolean") return { type: "boolean", default: parsed };
  if (typeof parsed === "string") return { type: "string", default: parsed };
  if ("int" in parsed) return { type: "integer", default: parsed.int };
  return { type: "number", default: parsed.float };
};

const EMPTY_SPLIT = Object.freeze({
  parsed: false,
  mappingVars: [],
  configParams: [],
  functionParamsSchema: {},
  acceptsExtra: false,
});

// Split an `evaluate(...)` signature into row variables (mapped to columns)
// and static parameters. A parameter is static only when it is not
// input/output/expected and has an int, float, bool or str literal default,
// e.g. `max_words_length=100`. Mirrors the backend's code_eval_signature.py.
export const splitCodeEvaluateParams = (code, language) => {
  if (!code) return { ...EMPTY_SPLIT };

  let raw;
  const isPython = !language || language === "python";
  if (isPython) {
    const m = code.match(/def\s+evaluate\s*\(([\s\S]*?)\)\s*(->[^:]*)?:/);
    if (!m) return { ...EMPTY_SPLIT };
    raw = m[1].replace(/#[^\n]*/g, "");
  } else if (language === "javascript") {
    const m = code.match(/function\s+evaluate\s*\(\s*\{([\s\S]*?)\}\s*\)/);
    if (!m) return { ...EMPTY_SPLIT };
    raw = m[1].replace(/\/\*[\s\S]*?\*\//g, "").replace(/\/\/[^\n]*/g, "");
  } else {
    return { ...EMPTY_SPLIT };
  }

  const mappingVars = [];
  const configParams = [];
  const functionParamsSchema = {};
  const seen = new Set();
  let acceptsExtra = false;

  for (const part of splitTopLevelCommas(raw)) {
    const trimmed = part.trim();
    if (!trimmed) continue;
    if (trimmed.startsWith("**") || trimmed.startsWith("...")) {
      acceptsExtra = true;
      continue;
    }
    if (trimmed.startsWith("*") || trimmed === "/") continue;
    const eqIdx = trimmed.indexOf("=");
    const left = eqIdx >= 0 ? trimmed.slice(0, eqIdx) : trimmed;
    const right = eqIdx >= 0 ? trimmed.slice(eqIdx + 1) : "";
    const name = left.split(":")[0].trim();
    if (!name || RESERVED_CODE_PARAMS.has(name) || seen.has(name)) continue;
    seen.add(name);
    const parsed =
      eqIdx >= 0 && !STANDARD_MAPPING_VARS.has(name)
        ? parseStaticDefault(right, isPython)
        : NO_DEFAULT;
    if (parsed === NO_DEFAULT) {
      mappingVars.push(name);
      continue;
    }
    configParams.push(name);
    functionParamsSchema[name] = schemaEntryFor(parsed);
  }

  return {
    parsed: true,
    mappingVars,
    configParams,
    functionParamsSchema,
    acceptsExtra,
  };
};

// The schema a code eval stores, given the live signature and what is saved.
// Mirrors derive_function_params_schema in code_eval_signature.py: returns the
// stored schema unchanged when the code can't be parsed; otherwise the live
// static params (keeping stored metadata such as a description) plus stored
// entries the code can still accept: a still-declared name, or any name when
// the signature takes **kwargs / ...rest.
export const mergeCodeFunctionParamsSchema = (split, storedSchema) => {
  const stored =
    storedSchema && typeof storedSchema === "object" ? storedSchema : {};
  if (!split?.parsed) return stored;
  const declared = new Set([...split.mappingVars, ...split.configParams]);
  const result = {};
  for (const [name, entry] of Object.entries(stored)) {
    if (name in split.functionParamsSchema) continue;
    if (declared.has(name) || split.acceptsExtra) result[name] = entry;
  }
  for (const [name, entry] of Object.entries(split.functionParamsSchema)) {
    const previous = stored[name];
    const merged =
      previous && typeof previous === "object" ? { ...previous } : {};
    delete merged.required;
    delete merged.nullable;
    result[name] = { ...merged, ...entry };
  }
  return result;
};

// Task bindings must distinguish a verified empty entry point from code we
// can't describe. Mask comments and string contents before reading syntax;
// neither a docstring nor a commented example is an executable definition.
const pythonTrivia = /'''[\s\S]*?'''|"""[\s\S]*?"""|'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*"|#[^\n]*/g;
const nonCallableInitializers = new Set([
  "ObjectExpression", "ArrayExpression", "Literal", "TemplateLiteral",
]);

// Both JS runners pass one object to the top-level evaluate (or main).
// Read the program's declarations, never nested declarations or source text.
function javascriptTaskInputs(code) {
  let body;
  try {
    ({ body } = parse(code, { ecmaVersion: "latest", sourceType: "script" }));
  } catch {
    return null;
  }
  const entries = new Map();
  for (const node of body) {
    if (node.type === "FunctionDeclaration") entries.set(node.id.name, node);
    if (node.type === "VariableDeclaration") {
      for (const { id, init } of node.declarations) {
        if (id.type !== "Identifier" || !init) continue;
        // The runners test typeof evaluate before trying main. A constant
        // literal cannot become callable; a factory, alias or mutable
        // binding is not proof of that, so keep its unknown AST node.
        const nonCallable = node.kind === "const" && nonCallableInitializers.has(init.type);
        entries.set(id.name, nonCallable ? null : init);
      }
    }
  }
  const fn = entries.get("evaluate") ?? entries.get("main");
  if (!fn?.params) return null;
  if (!fn.params.length) return [];
  const [arg] = fn.params;
  const pattern = arg.type === "AssignmentPattern" ? arg.left : arg;
  if (fn.params.length !== 1 || pattern.type !== "ObjectPattern") return null;
  const inputs = [];
  for (const property of pattern.properties) {
    if (property.type === "RestElement") continue;
    const key = property.key;
    const name = key.type === "Literal" ? key.value : !property.computed && key.name;
    if (typeof name !== "string") return null;
    // settings: {cutoff = 0.5} still requires the settings object. Only an
    // assignment on the property itself supplies a default for that key.
    inputs.push({ name, required: property.value.type !== "AssignmentPattern" });
  }
  return inputs;
}

export function taskCodeInputs(code, language = "python") {
  if (!code) return null;
  if (language === "javascript") return javascriptTaskInputs(code);
  if (language !== "python") return null;
  const text = code.replace(pythonTrivia, (token) =>
    token.replace(/[^\n]/g, /^['"]/.test(token) ? "~" : " "),
  );
  const definitions = /^def[ \t]+(evaluate|main)\s*\(/gm;
  const starts = {};
  for (const m of text.matchAll(definitions)) {
    starts[m[1]] = m.index + m[0].length;
  }
  const start = starts.evaluate ?? starts.main;
  if (start === undefined) return null;
  let end = start;
  let depth = 1;
  for (; end < text.length && depth; end++) {
    if (text[end] === "(") depth++;
    else if (text[end] === ")") depth--;
  }
  if (depth) return null;
  const args = text.slice(start, end - 1).trim();
  const inputs = [];
  for (const raw of splitTopLevelCommas(args)) {
    const param = raw.trim();
    if (!param || param.startsWith("*") || param.startsWith("...")) continue;
    // Positional-only Python parameters can't be supplied via fn(**args).
    if (param === "/") return null;
    const name = /^([A-Za-z_$][\w$]*)\s*(?=[:=]|$)/.exec(param)?.[1];
    if (!name) return null;
    if (name === "context") continue; // supplied by both runners
    // Both Python runners supply standard row arguments (even when missing)
    // rather than relying on their signature defaults. For a nonstandard
    // default the local runner omits the argument, the HTTP runner passes
    // None; allow an explicit override without promising identical results.
    const rowArg = ["input", "output", "expected"].includes(name);
    inputs.push({ name, required: rowArg || !param.includes("=") });
  }
  return inputs;
}

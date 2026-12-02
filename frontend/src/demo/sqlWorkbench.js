/* Demo SQL workbench for the hosted prototype: a small SQL engine over the
   demo project's traces, so the Query tab answers what is typed. Handles
   SELECT … FROM spans|traces|sessions|eval_scores with WHERE, GROUP BY,
   HAVING, ORDER BY and LIMIT, the common aggregates and a few functions.
   Anything else answers with a clear error, as the real compiler does. */
import { tracesOf } from "./tracing";

const MODELS = ["gpt-4o-mini", "gpt-4o", "claude-3-5-sonnet"];
const TOOLS = ["lookup_order", "search_policy", "issue_refund", "check_inventory"];
const EVALUATORS = ["Task completion", "Tone", "Groundedness"];

const COLS = {
  spans: [
    ["span_id", "String"], ["trace_id", "String"], ["session_id", "String"], ["name", "String"],
    ["observation_type", "String"], ["model", "String"], ["status", "String"], ["latency_ms", "UInt32"],
    ["total_tokens", "UInt32"], ["prompt_tokens", "UInt32"], ["completion_tokens", "UInt32"],
    ["cost", "Float64"], ["start_time", "DateTime64(3)"], ["end_time", "DateTime64(3)"],
  ],
  traces: [
    ["trace_id", "String"], ["name", "String"], ["session_id", "String"], ["status", "String"],
    ["input", "String"], ["output", "String"], ["latency_ms", "UInt32"], ["total_tokens", "UInt32"],
    ["cost", "Float64"], ["start_time", "DateTime64(3)"],
  ],
  sessions: [
    ["session_id", "String"], ["traces", "UInt32"], ["first_message", "String"], ["start_time", "DateTime64(3)"],
    ["duration_s", "UInt32"], ["total_tokens", "UInt32"], ["total_cost", "Float64"],
  ],
  eval_scores: [
    ["trace_id", "String"], ["evaluator", "String"], ["score", "Float64"], ["passed", "UInt8"], ["created_at", "DateTime64(3)"],
  ],
};
const DESCRIPTIONS = {
  spans: "One row per span: LLM calls, tool calls and the conversation root",
  traces: "One row per trace (a conversation turn)",
  sessions: "Traces grouped by session",
  eval_scores: "Evaluator scores attached to traces",
};

const iso = (v) => String(v).replace("T", " ").replace("Z", "");

/* The rows of each dataset for one project, built from its demo traces. */
const tablesOf = (pid) => {
  const traces = tracesOf(pid);
  const spans = [];
  const scores = [];
  traces.forEach((t, i) => {
    const model = MODELS[i % MODELS.length];
    const prompt = Math.round(t.total_tokens * 0.72);
    spans.push({
      span_id: `${t.trace_id}-root`, trace_id: t.trace_id, session_id: t.session_id, name: "conversation",
      observation_type: "chain", model: null, status: t.status, latency_ms: t.latency, total_tokens: 0,
      prompt_tokens: 0, completion_tokens: 0, cost: 0, start_time: iso(t.start_time), end_time: iso(t.end_time),
    });
    spans.push({
      span_id: `${t.trace_id}-llm`, trace_id: t.trace_id, session_id: t.session_id, name: "llm call",
      observation_type: "llm", model, status: t.status, latency_ms: Math.round(t.latency * 0.8),
      total_tokens: t.total_tokens, prompt_tokens: prompt, completion_tokens: t.total_tokens - prompt,
      cost: t.cost, start_time: iso(t.start_time), end_time: iso(t.end_time),
    });
    if (i % 2 === 0) {
      spans.push({
        span_id: `${t.trace_id}-tool`, trace_id: t.trace_id, session_id: t.session_id, name: TOOLS[i % TOOLS.length],
        observation_type: "tool", model: null, status: i % 8 === 0 ? "ERROR" : "OK", latency_ms: 80 + ((i * 41) % 320),
        total_tokens: 0, prompt_tokens: 0, completion_tokens: 0, cost: 0, start_time: iso(t.start_time), end_time: iso(t.end_time),
      });
    }
    EVALUATORS.forEach((evaluator, k) => {
      const score = +(0.55 + (((i * 7 + k * 13) % 40) / 100) - (t.status === "ERROR" ? 0.3 : 0)).toFixed(2);
      scores.push({ trace_id: t.trace_id, evaluator, score, passed: score >= 0.7 ? 1 : 0, created_at: iso(t.end_time) });
    });
  });
  const bySession = new Map();
  traces.forEach((t) => {
    const s = bySession.get(t.session_id) || { session_id: t.session_id, traces: 0, first_message: t.input, start_time: iso(t.start_time), duration_s: 0, total_tokens: 0, total_cost: 0 };
    s.traces += 1;
    s.total_tokens += t.total_tokens;
    s.total_cost = +(s.total_cost + t.cost).toFixed(4);
    s.duration_s += Math.round(t.latency / 100);
    s.first_message = t.input;
    s.start_time = iso(t.start_time);
    bySession.set(t.session_id, s);
  });
  return {
    spans,
    traces: traces.map((t) => ({
      trace_id: t.trace_id, name: t.trace_name, session_id: t.session_id, status: t.status, input: t.input, output: t.output,
      latency_ms: t.latency, total_tokens: t.total_tokens, cost: t.cost, start_time: iso(t.start_time),
    })),
    sessions: [...bySession.values()],
    eval_scores: scores,
  };
};

/* ---------- tokenizer and parser ---------- */
const KEYWORDS = new Set(["select", "from", "where", "group", "order", "having", "limit", "by", "as", "and", "or", "not", "in", "like", "is", "null", "between", "asc", "desc", "distinct", "case", "when", "then", "else", "end", "offset"]);
const REJECTED = ["join", "union", "insert", "update", "delete", "drop", "alter", "create", "truncate", "with", "into", "settings", "format", "final", "prewhere", "over", "window"];

const tokenize = (sql) => {
  const out = [];
  const re = /\s+|--[^\n]*|\/\*[\s\S]*?\*\/|(\d+\.?\d*(?:e[+-]?\d+)?)|'((?:[^'\\]|\\.|'')*)'|`([^`]+)`|"([^"]+)"|([A-Za-z_][A-Za-z0-9_.]*)|(<=|>=|!=|<>|\|\||[=<>+\-*/%(),])|(.)/giy;
  let m;
  while ((m = re.exec(sql)) !== null) {
    if (m[1] !== undefined) out.push({ t: "num", v: Number(m[1]) });
    else if (m[2] !== undefined) out.push({ t: "str", v: m[2].replace(/\\(.)/g, "$1").replace(/''/g, "'") });
    else if (m[3] !== undefined || m[4] !== undefined) out.push({ t: "id", v: m[3] ?? m[4] });
    else if (m[5] !== undefined) out.push(KEYWORDS.has(m[5].toLowerCase()) ? { t: "kw", v: m[5].toLowerCase() } : { t: "id", v: m[5], word: true });
    else if (m[6] !== undefined) out.push({ t: "op", v: m[6] });
    else if (m[7] !== undefined) throw new Error(`Unexpected character "${m[7]}"`);
  }
  return out;
};

const AGGS = new Set(["count", "countif", "sum", "sumif", "avg", "avgif", "min", "max", "uniq", "uniqexact", "any", "quantile", "median"]);

class Parser {
  constructor(tokens) { this.k = tokens; this.i = 0; }
  peek(o = 0) { return this.k[this.i + o]; }
  next() { return this.k[this.i++]; }
  isKw(v, o = 0) { const t = this.peek(o); return t && t.t === "kw" && t.v === v; }
  isOp(v, o = 0) { const t = this.peek(o); return t && t.t === "op" && t.v === v; }
  eatKw(v) { if (this.isKw(v)) { this.i++; return true; } return false; }
  eatOp(v) { if (this.isOp(v)) { this.i++; return true; } return false; }
  expectOp(v) { if (!this.eatOp(v)) throw new Error(`Expected "${v}"${this.peek() ? ` near "${this.peek().v}"` : " at the end of the query"}`); }
  done() { return this.i >= this.k.length; }

  expr(min = 0) {
    let left = this.unary();
    for (;;) {
      const t = this.peek();
      if (!t) break;
      let op = null; let prec = 0;
      if (t.t === "kw" && t.v === "or") { op = "or"; prec = 1; }
      else if (t.t === "kw" && t.v === "and") { op = "and"; prec = 2; }
      else if (t.t === "op" && ["=", "!=", "<>", "<", ">", "<=", ">="].includes(t.v)) { op = t.v === "<>" ? "!=" : t.v; prec = 4; }
      else if (t.t === "kw" && (t.v === "like" || t.v === "in" || t.v === "is" || t.v === "between" || (t.v === "not" && this.peek(1)?.t === "kw" && ["like", "in", "between"].includes(this.peek(1).v)))) { op = "special"; prec = 4; }
      else if (t.t === "op" && ["+", "-", "||"].includes(t.v)) { op = t.v; prec = 5; }
      else if (t.t === "op" && ["*", "/", "%"].includes(t.v)) { op = t.v; prec = 6; }
      if (!op || prec <= min) break;
      if (op === "special") { left = this.special(left); continue; }
      this.i++;
      const right = this.expr(prec);
      left = { k: "bin", op, l: left, r: right };
    }
    return left;
  }
  special(left) {
    let neg = false;
    if (this.eatKw("not")) neg = true;
    if (this.eatKw("like")) { const r = this.expr(4); return { k: "like", neg, l: left, r }; }
    if (this.eatKw("in")) {
      this.expectOp("(");
      const items = [];
      do items.push(this.expr()); while (this.eatOp(","));
      this.expectOp(")");
      return { k: "in", neg, l: left, items };
    }
    if (this.eatKw("between")) { const lo = this.expr(4); if (!this.eatKw("and")) throw new Error("Expected AND in BETWEEN"); const hi = this.expr(4); return { k: "between", neg, l: left, lo, hi }; }
    if (this.eatKw("is")) { const n = this.eatKw("not"); if (!this.eatKw("null")) throw new Error("Expected NULL after IS"); return { k: "isnull", neg: n, l: left }; }
    throw new Error("Unsupported expression");
  }
  unary() {
    if (this.eatKw("not")) return { k: "not", e: this.expr(3) };
    if (this.eatOp("-")) return { k: "bin", op: "-", l: { k: "num", v: 0 }, r: this.unary() };
    return this.primary();
  }
  primary() {
    const t = this.next();
    if (!t) throw new Error("Unexpected end of the query");
    if (t.t === "num") return { k: "num", v: t.v };
    if (t.t === "str") return { k: "str", v: t.v };
    if (t.t === "op" && t.v === "(") { const e = this.expr(); this.expectOp(")"); return e; }
    if (t.t === "op" && t.v === "*") return { k: "star" };
    if (t.t === "kw" && t.v === "null") return { k: "null" };
    if (t.t === "kw" && t.v === "case") {
      const whens = [];
      while (this.eatKw("when")) { const c = this.expr(); if (!this.eatKw("then")) throw new Error("Expected THEN"); whens.push([c, this.expr()]); }
      const other = this.eatKw("else") ? this.expr() : { k: "null" };
      if (!this.eatKw("end")) throw new Error("Expected END");
      return { k: "case", whens, other };
    }
    if (t.t === "id") {
      if (t.word && REJECTED.includes(t.v.toLowerCase()) && !this.isOp("(")) throw new Error(`"${t.v.toUpperCase()}" is not supported in this workbench`);
      if (this.isOp("(")) {
        this.i++;
        const args = [];
        if (!this.isOp(")")) do { args.push(this.expr()); } while (this.eatOp(","));
        this.expectOp(")");
        let params = null;
        const name = t.v.toLowerCase();
        if (name === "quantile" && this.isOp("(")) {
          this.i++;
          params = args;
          const real = [];
          do real.push(this.expr()); while (this.eatOp(","));
          this.expectOp(")");
          return { k: "fn", name, params, args: real };
        }
        return { k: "fn", name, args };
      }
      return { k: "col", name: t.v };
    }
    throw new Error(`Unexpected "${t.v}"`);
  }
}

const hasAgg = (n) => {
  if (!n || typeof n !== "object") return false;
  if (n.k === "fn" && AGGS.has(n.name)) return true;
  return Object.values(n).some((v) => (Array.isArray(v) ? v.some((x) => (Array.isArray(x) ? x.some(hasAgg) : hasAgg(x))) : hasAgg(v)));
};

/* ---------- evaluation ---------- */
const num = (v) => (v === null || v === undefined || v === "" ? null : Number(v));
const like = (s, pat) => new RegExp(`^${String(pat).replace(/[.+^${}()|[\]\\]/g, "\\$&").replace(/%/g, ".*").replace(/_/g, ".")}$`, "i").test(String(s ?? ""));

const evalNode = (n, rows, schema) => {
  const row = rows[0] || {};
  const ev = (x) => evalNode(x, rows, schema);
  switch (n.k) {
    case "num": case "str": return n.v;
    case "null": return null;
    case "star": return 1;
    case "col": {
      if (!(n.name in schema) && !(n.name in row)) throw new Error(`Unknown column "${n.name}"`);
      return row[n.name] ?? null;
    }
    case "not": return !ev(n.e);
    case "bin": {
      if (n.op === "and") return Boolean(ev(n.l)) && Boolean(ev(n.r));
      if (n.op === "or") return Boolean(ev(n.l)) || Boolean(ev(n.r));
      const a = ev(n.l); const b = ev(n.r);
      switch (n.op) {
        case "=": return a === b || (a !== null && b !== null && String(a) === String(b));
        case "!=": return !(a === b || (a !== null && b !== null && String(a) === String(b)));
        case "<": return a < b; case ">": return a > b; case "<=": return a <= b; case ">=": return a >= b;
        case "+": return num(a) + num(b);
        case "-": return num(a) - num(b);
        case "*": return num(a) * num(b);
        case "/": return num(b) === 0 ? null : num(a) / num(b);
        case "%": return num(a) % num(b);
        case "||": return `${a ?? ""}${b ?? ""}`;
        default: throw new Error(`Unsupported operator ${n.op}`);
      }
    }
    case "like": { const r = like(ev(n.l), ev(n.r)); return n.neg ? !r : r; }
    case "in": { const v = ev(n.l); const r = n.items.some((i) => String(ev(i)) === String(v)); return n.neg ? !r : r; }
    case "between": { const v = ev(n.l); const r = v >= ev(n.lo) && v <= ev(n.hi); return n.neg ? !r : r; }
    case "isnull": { const r = ev(n.l) === null; return n.neg ? !r : r; }
    case "case": { for (const [c, v] of n.whens) if (ev(c)) return ev(v); return ev(n.other); }
    case "fn": return evalFn(n, rows, schema);
    default: throw new Error("Unsupported expression");
  }
};

const perRow = (arg, rows, schema) => rows.map((r) => evalNode(arg, [r], schema));
const quantile = (vals, p) => {
  const v = vals.filter((x) => x !== null).map(Number).sort((a, b) => a - b);
  if (!v.length) return null;
  const idx = Math.min(v.length - 1, Math.max(0, Math.ceil(p * v.length) - 1));
  return v[idx];
};

const evalFn = (n, rows, schema) => {
  const a = n.args;
  const ev = (x) => evalNode(x, rows, schema);
  switch (n.name) {
    case "count": {
      if (!a.length || a[0].k === "star") return rows.length;
      return perRow(a[0], rows, schema).filter((v) => v !== null).length;
    }
    case "countif": return rows.filter((r) => evalNode(a[0], [r], schema)).length;
    case "sum": return perRow(a[0], rows, schema).reduce((s, v) => s + (num(v) || 0), 0);
    case "sumif": return rows.filter((r) => evalNode(a[1], [r], schema)).reduce((s, r) => s + (num(evalNode(a[0], [r], schema)) || 0), 0);
    case "avg": { const v = perRow(a[0], rows, schema).map(num).filter((x) => x !== null); return v.length ? v.reduce((s, x) => s + x, 0) / v.length : null; }
    case "avgif": { const v = rows.filter((r) => evalNode(a[1], [r], schema)).map((r) => num(evalNode(a[0], [r], schema))).filter((x) => x !== null); return v.length ? v.reduce((s, x) => s + x, 0) / v.length : null; }
    case "min": { const v = perRow(a[0], rows, schema).filter((x) => x !== null); return v.length ? v.reduce((m, x) => (x < m ? x : m)) : null; }
    case "max": { const v = perRow(a[0], rows, schema).filter((x) => x !== null); return v.length ? v.reduce((m, x) => (x > m ? x : m)) : null; }
    case "uniq": case "uniqexact": return new Set(perRow(a[0], rows, schema).filter((v) => v !== null)).size;
    case "any": return perRow(a[0], rows, schema)[0] ?? null;
    case "median": return quantile(perRow(a[0], rows, schema), 0.5);
    case "quantile": return quantile(perRow(a[0], rows, schema), Number(evalNode(n.params[0], rows, schema)));
    case "round": { const v = num(ev(a[0])); if (v === null) return null; const d = a[1] ? num(ev(a[1])) : 0; return Math.round(v * 10 ** d) / 10 ** d; }
    case "floor": return Math.floor(num(ev(a[0])));
    case "ceil": return Math.ceil(num(ev(a[0])));
    case "abs": return Math.abs(num(ev(a[0])));
    case "lower": return String(ev(a[0]) ?? "").toLowerCase();
    case "upper": return String(ev(a[0]) ?? "").toUpperCase();
    case "length": return String(ev(a[0]) ?? "").length;
    case "tostring": return String(ev(a[0]) ?? "");
    case "touint32": case "toint32": case "tofloat64": return num(ev(a[0]));
    case "concat": return a.map((x) => ev(x) ?? "").join("");
    case "coalesce": { for (const x of a) { const v = ev(x); if (v !== null && v !== undefined) return v; } return null; }
    case "if": return ev(a[0]) ? ev(a[1]) : ev(a[2]);
    case "todate": { const v = ev(a[0]); return v ? String(v).slice(0, 10) : null; }
    case "tostartofday": { const v = ev(a[0]); return v ? `${String(v).slice(0, 10)} 00:00:00` : null; }
    case "tostartofhour": { const v = ev(a[0]); return v ? `${String(v).slice(0, 13)}:00:00` : null; }
    default: throw new Error(`Function "${n.name}" is not in the workbench's allow-list`);
  }
};

/* ---------- statement ---------- */
const splitTop = (tokens, ...names) => {
  /* Positions of the top-level clause keywords. */
  const pos = {};
  let depth = 0;
  tokens.forEach((t, i) => {
    if (t.t === "op" && t.v === "(") depth += 1;
    else if (t.t === "op" && t.v === ")") depth -= 1;
    else if (depth === 0 && t.t === "kw" && names.includes(t.v)) {
      if (t.v === "group" || t.v === "order") { if (tokens[i + 1]?.v === "by") pos[t.v] = i; }
      else if (!(t.v in pos)) pos[t.v] = i;
    }
  });
  return pos;
};

const slice = (tokens, from, to) => tokens.slice(from, to === undefined ? tokens.length : to);

const parseList = (tokens) => {
  const out = [];
  if (!tokens.length) return out;
  const p = new Parser(tokens);
  do {
    const e = p.expr();
    let alias = null;
    if (p.eatKw("as")) alias = p.next()?.v;
    else if (p.peek()?.t === "id" && !p.isOp(",")) alias = p.next().v;
    let dir = "asc";
    if (p.eatKw("desc")) dir = "desc"; else p.eatKw("asc");
    out.push({ e, alias, dir });
  } while (p.eatOp(","));
  if (!p.done()) throw new Error(`Unexpected "${p.peek().v}"`);
  return out;
};

const exprText = (n) => {
  switch (n.k) {
    case "col": return n.name;
    case "num": return String(n.v);
    case "str": return `'${n.v}'`;
    case "star": return "*";
    case "fn": return `${n.name}(${n.args.map(exprText).join(", ")})`;
    case "bin": return `${exprText(n.l)} ${n.op} ${exprText(n.r)}`;
    default: return "expr";
  }
};

export function runSql(sql, projectId) {
  const text = String(sql || "").trim().replace(/;+\s*$/, "");
  if (!text) throw new Error("Enter a SQL query to run.");
  if (/;/.test(text.replace(/'[^']*'/g, ""))) throw new Error("Only one statement can run at a time.");
  const tokens = tokenize(text);
  if (!tokens.length || tokens[0].v !== "select") throw new Error("Only SELECT queries can run in the workbench.");
  const bad = tokens.find((t) => t.word && REJECTED.includes(t.v.toLowerCase()) && !(tokens[tokens.indexOf(t) + 1]?.v === "(" ));
  if (bad) throw new Error(`"${bad.v.toUpperCase()}" is not supported in the workbench: no joins, unions, subqueries or settings.`);
  if (tokens.slice(1).some((t, i) => t.t === "kw" && t.v === "select" && tokens[i]?.v === "(")) throw new Error("Subqueries are not supported in the workbench.");

  const pos = splitTop(tokens, "select", "from", "where", "group", "order", "having", "limit");
  if (pos.from === undefined) throw new Error("Add a FROM clause naming a dataset, for example FROM spans.");
  const end = (key) => {
    const later = ["from", "where", "group", "having", "order", "limit"].map((k) => pos[k]).filter((p) => p !== undefined && p > pos[key]);
    return later.length ? Math.min(...later) : tokens.length;
  };
  const fromTokens = slice(tokens, pos.from + 1, end("from"));
  const tableName = fromTokens[0]?.v;
  if (!tableName || fromTokens.length > 3) throw new Error("FROM must name exactly one dataset.");
  const table = tablesOf(projectId)[tableName];
  if (!table) throw new Error(`Unknown dataset "${tableName}". Available: ${Object.keys(COLS).join(", ")}.`);
  const schema = Object.fromEntries(COLS[tableName].map(([n]) => [n, true]));
  const colType = Object.fromEntries(COLS[tableName]);

  let selectTokens = slice(tokens, 1, end("select"));
  let distinct = false;
  if (selectTokens[0]?.t === "kw" && selectTokens[0].v === "distinct") { distinct = true; selectTokens = selectTokens.slice(1); }
  const items = parseList(selectTokens);
  if (!items.length) throw new Error("Select at least one column.");
  const expanded = [];
  items.forEach((it) => {
    if (it.e.k === "star") COLS[tableName].forEach(([n]) => expanded.push({ e: { k: "col", name: n }, alias: n }));
    else expanded.push(it);
  });
  const named = expanded.map((it, i) => ({ ...it, name: it.alias || (it.e.k === "col" ? it.e.name : exprText(it.e) || `expr_${i + 1}`) }));

  const where = pos.where !== undefined ? new Parser(slice(tokens, pos.where + 1, end("where"))).expr() : null;
  const groupItems = pos.group !== undefined ? parseList(slice(tokens, pos.group + 2, end("group"))) : [];
  const having = pos.having !== undefined ? new Parser(slice(tokens, pos.having + 1, end("having"))).expr() : null;
  const orderItems = pos.order !== undefined ? parseList(slice(tokens, pos.order + 2, end("order"))) : [];
  let limit = 10000;
  if (pos.limit !== undefined) {
    const lt = slice(tokens, pos.limit + 1, end("limit")).filter((t) => !(t.t === "op" && t.v === ","));
    if (!lt.length || lt[0].t !== "num") throw new Error("LIMIT takes a number.");
    limit = lt[0].v;
  }

  const started = performance.now();
  let rows = where ? table.filter((r) => Boolean(evalNode(where, [r], schema))) : table.slice();
  const aggregated = named.some((it) => hasAgg(it.e)) || groupItems.length > 0 || (having && hasAgg(having));

  const resolveRef = (ref) => {
    if (ref.e.k === "num") return named[ref.e.v - 1]?.e || ref.e;
    if (ref.e.k === "col") { const hit = named.find((it) => it.alias === ref.e.name); if (hit) return hit.e; }
    return ref.e;
  };

  let groups;
  if (aggregated) {
    named.forEach((it) => {
      if (!hasAgg(it.e) && !groupItems.length) throw new Error(`"${it.name}" must appear in GROUP BY or be inside an aggregate.`);
    });
    const keys = groupItems.map(resolveRef);
    const map = new Map();
    rows.forEach((r) => {
      const key = JSON.stringify(keys.map((k) => evalNode(k, [r], schema)));
      if (!map.has(key)) map.set(key, []);
      map.get(key).push(r);
    });
    if (!groupItems.length && !map.size) map.set("[]", []);
    groups = [...map.values()];
    if (groupItems.length) {
      /* A plain column in SELECT must be a grouping key. */
      const keyText = keys.map(exprText);
      named.forEach((it) => {
        if (!hasAgg(it.e) && !keyText.includes(exprText(it.e)) && it.e.k === "col") throw new Error(`"${it.name}" must appear in GROUP BY or be inside an aggregate.`);
      });
    }
    if (having) groups = groups.filter((g) => Boolean(evalNode(having, g, schema)));
  } else {
    groups = rows.map((r) => [r]);
  }

  let out = groups.map((g) => ({ g, values: named.map((it) => evalNode(it.e, g, schema)) }));
  if (distinct) {
    const seen = new Set();
    out = out.filter((o) => { const k = JSON.stringify(o.values); if (seen.has(k)) return false; seen.add(k); return true; });
  }
  if (orderItems.length) {
    const keyOf = (o, it) => {
      const ref = it.e;
      if (ref.k === "num") return o.values[ref.v - 1];
      if (ref.k === "col") { const i = named.findIndex((n) => n.name === ref.name); if (i >= 0) return o.values[i]; }
      return evalNode(ref, o.g, schema);
    };
    out.sort((x, y) => {
      for (const it of orderItems) {
        const a = keyOf(x, it); const b = keyOf(y, it);
        if (a === b) continue;
        if (a === null) return 1;
        if (b === null) return -1;
        const c = a < b ? -1 : 1;
        return it.dir === "desc" ? -c : c;
      }
      return 0;
    });
  }
  const truncated = out.length > 10000;
  out = out.slice(0, Math.min(limit, 10000));

  const columns = named.map((it, i) => {
    let type = "String";
    if (it.e.k === "col") type = colType[it.e.name] || "String";
    else if (it.e.k === "fn") {
      if (["count", "countif", "uniq", "uniqexact"].includes(it.e.name)) type = "UInt64";
      else if (["sum", "avg", "quantile", "median", "round", "sumif", "avgif"].includes(it.e.name)) type = "Float64";
      else if (["min", "max", "any"].includes(it.e.name)) type = it.e.args[0]?.k === "col" ? colType[it.e.args[0].name] || "Float64" : "Float64";
      else if (it.e.name === "todate") type = "Date";
    } else if (typeof out[0]?.values[i] === "number") type = "Float64";
    return { name: it.name, type };
  });
  const clean = (v) => (typeof v === "number" ? (Number.isInteger(v) ? v : +v.toFixed(4)) : typeof v === "boolean" ? (v ? 1 : 0) : v);
  return {
    columns,
    rows: out.map((o) => o.values.map(clean)),
    elapsed_ms: Math.max(2, Math.round(performance.now() - started) + 3),
    truncated,
    dataset: tableName,
    scanned: table.length,
  };
}

/* ---------- catalog, jobs, saved queries ---------- */
const EXAMPLES = [
  { id: "model-tokens", title: "Tokens and cost by model", description: "Which models the project spends on", datasets: ["spans"], sql: "SELECT model, count() AS calls, sum(total_tokens) AS tokens, round(sum(cost), 4) AS cost\nFROM spans\nWHERE observation_type = 'llm'\nGROUP BY model\nORDER BY tokens DESC" },
  { id: "slow-traces", title: "Slowest traces", description: "The ten slowest conversations and what the caller asked", datasets: ["traces"], sql: "SELECT trace_id, input, latency_ms, status\nFROM traces\nORDER BY latency_ms DESC\nLIMIT 10" },
  { id: "error-rate", title: "Errors by span type", description: "Where failures happen", datasets: ["spans"], sql: "SELECT observation_type, count() AS spans, countIf(status = 'ERROR') AS errors\nFROM spans\nGROUP BY observation_type\nORDER BY errors DESC" },
  { id: "tool-latency", title: "Tool call latency", description: "Average and p95 latency of each tool", datasets: ["spans"], sql: "SELECT name, count() AS calls, round(avg(latency_ms)) AS avg_ms, quantile(0.95)(latency_ms) AS p95_ms\nFROM spans\nWHERE observation_type = 'tool'\nGROUP BY name\nORDER BY calls DESC" },
  { id: "session-size", title: "Longest sessions", description: "Sessions with the most turns", datasets: ["sessions"], sql: "SELECT session_id, traces, total_tokens, total_cost\nFROM sessions\nORDER BY traces DESC\nLIMIT 10" },
  { id: "eval-pass", title: "Evaluator pass rate", description: "Share of traces passing each evaluator", datasets: ["eval_scores"], sql: "SELECT evaluator, count() AS traces, round(avg(score), 2) AS avg_score, round(100 * avg(passed), 1) AS pass_pct\nFROM eval_scores\nGROUP BY evaluator\nORDER BY pass_pct" },
];

export const sqlCatalog = () => ({
  version: 1,
  can_save: true,
  identity_semantics: "Raw storage IDs; merged identities are not consolidated.",
  datasets: Object.entries(COLS).map(([name, cols]) => ({
    name, description: DESCRIPTIONS[name], available: true, unavailable_reason: "",
    columns: cols.map(([n, type]) => ({ name: n, type })),
  })),
  examples: EXAMPLES,
});

export const sqlEstimate = (body) => {
  try {
    const r = runSql(body.sql, body.project_id);
    return {
      status: "ok",
      sources: [{ dataset: r.dataset, estimated: true, max_rows: r.scanned * 40, marks: Math.max(1, Math.ceil(r.scanned / 8)) }],
      max_rows_to_read: 10000000,
      exceeds_scan_bound: false,
      elapsed_ms: 4,
    };
  } catch (e) {
    return { status: "unavailable", reason: `This query will be rejected: ${e.message}`, sources: [], max_rows_to_read: 10000000, exceeds_scan_bound: null, elapsed_ms: 1 };
  }
};

const jobs = new Map();
let jobSeq = 0;
const seedSaved = () => [
  { id: "demo-sq-1", project_id: null, name: "Tokens by model", sql: EXAMPLES[0].sql, visibility: "project", chart: { type: "bar", x: "model", y: "tokens" }, window_hours: 168, created_by_id: "demo-user-2", created_at: "2026-11-03T10:00:00Z" },
  { id: "demo-sq-2", project_id: null, name: "Slow traces this week", sql: EXAMPLES[1].sql, visibility: "private", chart: { type: "table" }, window_hours: 168, created_by_id: "demo-user", created_at: "2026-11-05T14:30:00Z" },
];
let saved = null;
const savedList = () => (saved ||= seedSaved());

const makeJob = (sql, projectId) => {
  jobSeq += 1;
  const base = { id: `demo-sql-${jobSeq}`, sql, project_id: projectId, created_at: new Date().toISOString(), reused: false, expired: false };
  try {
    const result = runSql(sql, projectId);
    const job = { ...base, state: "succeeded", error: null, result, finished_at: new Date().toISOString() };
    jobs.set(job.id, job);
    return job;
  } catch (e) {
    const job = { ...base, state: "failed", error: e.message, result: null, finished_at: new Date().toISOString() };
    jobs.set(job.id, job);
    return job;
  }
};

export const sqlRun = (body) => makeJob(body.sql, body.project_id);
export const sqlRunSaved = (body) => {
  const q = savedList().find((s) => s.id === body.saved_query_id);
  return q ? makeJob(q.sql, body.project_id) : makeJob("", body.project_id);
};
export const sqlJob = (id) => jobs.get(id) || { id, state: "failed", error: "This query is no longer available. Run it again.", result: null };
export const sqlCancel = (id) => {
  const j = jobs.get(id);
  return j ? { ...j, state: j.state === "succeeded" ? j.state : "cancelled" } : { id, state: "cancelled" };
};
export const sqlHistory = (projectId) => ({
  items: [...jobs.values()].filter((j) => j.project_id === projectId).reverse().slice(0, 30).map((j) => ({ id: j.id, sql: j.sql, state: j.state, created_at: j.created_at, expired: false, error: j.error || undefined })),
  has_more: false,
});

export const sqlSavedList = (projectId) => ({ items: savedList().filter((s) => !s.project_id || s.project_id === projectId).map((s) => ({ ...s, project_id: projectId })), has_more: false });
export const sqlSavedGet = (id, projectId) => {
  const s = savedList().find((x) => x.id === id);
  return s ? { ...s, project_id: projectId } : { detail: "Saved query not found." };
};
export const sqlSavedWrite = (body, id) => {
  const list = savedList();
  if (id) {
    const i = list.findIndex((s) => s.id === id);
    if (i >= 0) { list[i] = { ...list[i], ...body, id }; return list[i]; }
  }
  const row = { id: `demo-sq-${list.length + 1}-${Date.now().toString(36)}`, created_by_id: "demo-user", created_at: new Date().toISOString(), ...body };
  list.push(row);
  return row;
};
export const sqlSavedDelete = (id) => { saved = savedList().filter((s) => s.id !== id); return {}; };

export const sqlDownload = (id, format) => {
  const j = jobs.get(id);
  const r = j?.result;
  if (!r) return new Blob([""], { type: "text/csv" });
  const esc = (v) => (v === null || v === undefined ? "" : /[",\n]/.test(String(v)) ? `"${String(v).replace(/"/g, '""')}"` : String(v));
  const csv = [r.columns.map((c) => esc(c.name)).join(","), ...r.rows.map((row) => row.map(esc).join(","))].join("\n");
  return new Blob([csv], { type: format === "parquet" ? "application/octet-stream" : "text/csv" });
};

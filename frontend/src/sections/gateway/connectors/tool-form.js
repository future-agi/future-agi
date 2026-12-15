// A form for one tool's arguments, built from the tool's JSON input schema.
//
// The form covers what a person can fill in without writing JSON: top-level
// text, number, integer, boolean and enum properties. A schema with any other
// property (an object, an array, a union, a $ref) has no form; the arguments
// are then edited as JSON. Nothing here reads or sends a request.

import { isWriteVerbTool, toolRuns } from "./catalog-model";

// The tool's name as a person reads it: its title, else its name with the
// server's prefix removed ("e2e-echo__echo" on server "e2e-echo" is "echo").
export function toolDisplayName(tool, serverId) {
  const title = typeof tool?.title === "string" ? tool.title.trim() : "";
  if (title) return title;
  const name = typeof tool?.name === "string" ? tool.name : "";
  const prefix = serverId ? `${serverId}__` : "";
  return prefix && name.startsWith(prefix) && name.length > prefix.length
    ? name.slice(prefix.length)
    : name;
}

const SIMPLE_TYPES = new Set(["string", "number", "integer", "boolean"]);

// Help text as plain words: markdown code ticks, bold marks and links read as
// their text ("`name:asc`" is "name:asc").
export function plainText(text) {
  if (typeof text !== "string") return "";
  return text
    .replace(/\[([^\]]+)\]\([^)\s]*\)/g, "$1")
    .replace(/\*\*([^*]+)\*\*/g, "$1")
    .replace(/`+([^`]*)`+/g, "$1")
    .trim();
}

// A schema default worth showing: not absent, not null and not the text
// "null" some API specs give an optional filter.
function usableDefault(value) {
  if (value === undefined || value === null) return undefined;
  if (typeof value === "string" && ["", "null"].includes(value.trim()))
    return undefined;
  return value;
}

const capitalized = (text) =>
  text ? `${text.charAt(0).toUpperCase()}${text.slice(1)}` : text;

const escaped = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

// The words a schema gives each enum value: an x-enum label list
// (x-enumNames, x-enum-varnames, enumNames, else x-enumDescriptions) or a
// oneOf of const and title, else the values the description spells out as
// "-1 any, 0 unconfirmed, 1 active" (only when it names every value, each
// once). Null when the schema gives none.
function enumLabels(spec, options) {
  const lists = [
    spec["x-enumNames"],
    spec["x-enum-names"],
    spec.enumNames,
    spec["x-enum-varnames"],
    spec["x-enumDescriptions"],
    spec["x-enum-descriptions"],
  ];
  for (const list of lists) {
    if (Array.isArray(list) && list.length === options.length) {
      if (list.every((label) => typeof label === "string" && label.trim()))
        return list.map((label) => plainText(label));
    }
  }
  if (
    spec["x-enumDescriptions"] &&
    typeof spec["x-enumDescriptions"] === "object" &&
    !Array.isArray(spec["x-enumDescriptions"])
  ) {
    const map = spec["x-enumDescriptions"];
    const labels = options.map((value) => map[String(value)]);
    if (labels.every((label) => typeof label === "string" && label.trim()))
      return labels.map((label) => plainText(label));
  }
  if (Array.isArray(spec.oneOf)) {
    const titles = options.map((value) => {
      const entry = spec.oneOf.find((item) => item && item.const === value);
      return typeof entry?.title === "string" ? entry.title.trim() : "";
    });
    if (titles.every(Boolean)) return titles;
  }
  const description = plainText(spec.description);
  if (!description) return null;
  const labels = options.map((value) => {
    const found = new RegExp(
      `(?:^|[\\s:(,;])${escaped(String(value))}\\s+(?:=\\s*|is\\s+|means\\s+)?([A-Za-z][A-Za-z ]{0,30}?)(?=\\s*[(,;.)]|\\s*$|\\s+or\\b)`,
    ).exec(description);
    return found ? capitalized(found[1].trim()) : "";
  });
  const distinct = new Set(labels.map((label) => label.toLowerCase()));
  return labels.every(Boolean) && distinct.size === labels.length
    ? labels
    : null;
}

function fieldOf(name, spec, required) {
  if (!spec || typeof spec !== "object" || Array.isArray(spec)) return null;
  const base = {
    name,
    label: typeof spec.title === "string" && spec.title ? spec.title : name,
    description: plainText(spec.description),
    required,
    default: usableDefault(spec.default),
  };
  if (Array.isArray(spec.enum) && spec.enum.length > 0) {
    const scalar = spec.enum.every(
      (value) => typeof value === "string" || typeof value === "number",
    );
    if (!scalar) return null;
    const labels = enumLabels(spec, spec.enum);
    return {
      ...base,
      kind: "enum",
      options: spec.enum,
      labels: spec.enum.map((value, index) => {
        const words = labels?.[index];
        return words && words !== String(value)
          ? `${words} (${value})`
          : String(value);
      }),
    };
  }
  if (spec.type === "boolean") return { ...base, kind: "boolean" };
  if (spec.type === "number" || spec.type === "integer") {
    return { ...base, kind: spec.type };
  }
  if (spec.type === "string") return { ...base, kind: "string" };
  return null;
}

// How an enum value reads in its dropdown: its label, else the value.
export function optionLabel(field, value) {
  const index = (field.options || []).findIndex(
    (option) => String(option) === String(value),
  );
  return index >= 0 && field.labels ? field.labels[index] : String(value);
}

// "Default: 20", "Default: Any (-1)": what the tool uses when the field is
// left empty, from the schema's default; empty when it gives none. A
// boolean's default is its starting tick, so it has no line.
export function defaultText(field) {
  if (!field || field.kind === "boolean" || field.default === undefined)
    return "";
  const shown =
    field.kind === "enum"
      ? optionLabel(field, field.default)
      : String(field.default);
  return `Default: ${shown}`;
}

// The form's fields, one per schema property in the schema's order; null when
// the schema has no form (a property of another shape, or no properties), in
// which case the arguments are edited as JSON.
export function formFields(schema) {
  const properties = schema?.properties;
  if (!properties || typeof properties !== "object") return null;
  const names = Object.keys(properties);
  if (names.length === 0) return null;
  const required = new Set(
    Array.isArray(schema.required) ? schema.required : [],
  );
  const fields = names.map((name) =>
    fieldOf(name, properties[name], required.has(name)),
  );
  return fields.every(Boolean) ? fields : null;
}

// What a field shows before anything is typed: its schema default, else empty.
export function startingValues(fields) {
  const values = {};
  (fields || []).forEach((field) => {
    const given = field.default;
    if (field.kind === "boolean") values[field.name] = given === true;
    else if (field.kind === "enum") {
      values[field.name] = given !== undefined ? String(given) : "";
    } else values[field.name] = given !== undefined ? String(given) : "";
  });
  return values;
}

// The arguments the form's values make, or the problem on each field. An
// empty optional field is left out; an empty required one is a problem. A
// boolean is sent when the schema requires it or it differs from its default.
export function buildArguments(fields, values) {
  const args = {};
  const problems = {};
  fields.forEach((field) => {
    const raw = values[field.name];
    if (field.kind === "boolean") {
      const checked = raw === true;
      if (field.required || checked !== (field.default === true)) {
        args[field.name] = checked;
      }
      return;
    }
    const text = typeof raw === "string" ? raw.trim() : "";
    if (text === "") {
      if (field.required) problems[field.name] = "This is required.";
      return;
    }
    if (field.kind === "enum") {
      const option = field.options.find((value) => String(value) === text);
      if (option === undefined)
        problems[field.name] = "Choose one of the options.";
      else args[field.name] = option;
      return;
    }
    if (field.kind === "number" || field.kind === "integer") {
      const value = Number(text);
      if (!Number.isFinite(value)) {
        problems[field.name] = "Enter a number.";
      } else if (field.kind === "integer" && !Number.isInteger(value)) {
        problems[field.name] = "Enter a whole number.";
      } else args[field.name] = value;
      return;
    }
    args[field.name] = String(raw);
  });
  return { args, problems };
}

// Values for the form from arguments typed as JSON, or null when the
// arguments hold something the form cannot show (a property it has no field
// for, or a value of the wrong type).
export function valuesFromArguments(fields, args) {
  if (!args || typeof args !== "object" || Array.isArray(args)) return null;
  const known = new Set(fields.map((field) => field.name));
  if (Object.keys(args).some((name) => !known.has(name))) return null;
  const values = startingValues(fields);
  for (const field of fields) {
    if (!(field.name in args)) continue;
    const value = args[field.name];
    if (field.kind === "boolean") {
      if (typeof value !== "boolean") return null;
      values[field.name] = value;
    } else if (SIMPLE_TYPES.has(field.kind) || field.kind === "enum") {
      if (typeof value !== "string" && typeof value !== "number") return null;
      values[field.name] = String(value);
    }
  }
  return values;
}

// The arguments as JSON text, for the "Edit as JSON" view.
export function argumentsJson(fields, values) {
  const { args } = buildArguments(fields, values);
  return JSON.stringify(args, null, 2);
}

// What the JSON arguments box asks for, from the tool's schema: its
// properties by path, one level into an object property ("body.query
// (required) and body.variables"), each marked when it is required.
const joined = (parts) =>
  parts.length < 2
    ? parts.join("")
    : `${parts.slice(0, -1).join(", ")} and ${parts[parts.length - 1]}`;
export function argumentsHint(schema) {
  const properties = schema?.properties;
  const names =
    properties && typeof properties === "object" ? Object.keys(properties) : [];
  if (names.length === 0) return "An object; {} when the tool takes nothing.";
  const required = new Set(
    Array.isArray(schema.required) ? schema.required : [],
  );
  const paths = [];
  names.forEach((name) => {
    const spec = properties[name] || {};
    const inner =
      spec.type === "object" &&
      spec.properties &&
      typeof spec.properties === "object"
        ? Object.keys(spec.properties)
        : [];
    if (inner.length === 0) {
      paths.push(required.has(name) ? `${name} (required)` : name);
      return;
    }
    const innerRequired = new Set(
      Array.isArray(spec.required) ? spec.required : [],
    );
    inner.forEach((key) =>
      paths.push(
        required.has(name) && innerRequired.has(key)
          ? `${name}.${key} (required)`
          : `${name}.${key}`,
      ),
    );
  });
  return `An object with ${joined(paths)}.`;
}

const isRecord = (value) =>
  value !== null && typeof value === "object" && !Array.isArray(value);

const compactKey = (key) => key.toLowerCase().replace(/[^a-z0-9]/g, "");
const HIDDEN_RESULT_NAME =
  /^(?:auth|headers|key|token)$|authorization|auth(?:enticate|entication|header|token)|api(?:key|token)|pass(?:word|wd)|secret|credential|(?:access|refresh|session|bearer)token|privatekey|cookie/;
const CREDENTIAL_SEGMENT =
  /^(?:bearer|otp|pin|pwd|session(?:id)?|signature|ssn)$|(?:key|secret|token|password)s?$/;

// Apply the same field-name rules to the preview and the raw result, at every
// level. Also check dotted and bracketed segments of flattened names.
function isHiddenResultField(key) {
  return (
    HIDDEN_RESULT_NAME.test(compactKey(key)) ||
    key.split(/[.[\]]/).some((segment) => {
      const name = compactKey(segment);
      return HIDDEN_RESULT_NAME.test(name) || CREDENTIAL_SEGMENT.test(name);
    }) ||
    // Header-style names such as "X-Auth": check each hyphen, underscore or
    // space separated word against the exact short names too.
    key
      .split(/[-_\s]/)
      .some((word) => /^(?:auth|token)$/.test(compactKey(word)))
  );
}

// The name before a line's first colon, or before its first equals sign,
// without list, quote, heading or emphasis marks around it
// ("- **Credential**: ...", "Credential = ...").
function lineFieldName(line, separator) {
  const end = line.indexOf(separator);
  if (end <= 0) return "";
  const name = line
    .slice(0, end)
    .replace(/^[\s>#*\u2022-]*(?:\d{1,3}[.)])?[\s*_`]*/, "");
  // Trim the trailing marks in one pass; an end-anchored pattern would
  // rescan a long run of spaces from every position.
  let last = name.length;
  while (last > 0 && /[\s*_`]/.test(name[last - 1])) last -= 1;
  return name.slice(0, last);
}

// An HTML tag, with quoted attribute values that may contain < or >.
const TAG_BODY = `[^<>"']*(?:(?:"[^"]*"|'[^']*')[^<>"']*)*`;
const HTML_TAG = new RegExp(`<${TAG_BODY}>`, "g");
const HTML_ENTITIES = {
  amp: "&",
  apos: "'",
  gt: ">",
  lt: "<",
  nbsp: " ",
  quot: '"',
};

// A table cell's text as it reads: without tags, with character references.
function cellName(cell) {
  return cell
    .replace(HTML_TAG, " ")
    .replace(
      /&(?:#(\d{1,7})|#x([\da-f]{1,6})|([a-z]{2,8}));?/gi,
      (reference, decimal, hex, name) => {
        if (name) return HTML_ENTITIES[name.toLowerCase()] ?? reference;
        const code = decimal ? Number(decimal) : parseInt(hex, 16);
        return code <= 0x10ffff ? String.fromCodePoint(code) : reference;
      },
    )
    .trim();
}

const isHiddenCell = (cell) => {
  const name = cellName(cell);
  return name !== "" && isHiddenResultField(name);
};

// The cells of a markdown table row, without blockquote marks or the outer
// pipes.
function tableCells(line) {
  return line
    .replace(/^[\s>]*/, "")
    .trim()
    .replace(/^\|/, "")
    .replace(/(?<!\\)\|$/, "")
    .split(/(?<!\\)\|/);
}

const isSeparatorCell = (cell) => /^\s*:?-+:?\s*$/.test(cell);

// A plain-text table names a value in every header cell (the row above the
// "---" row) and in the first cell of each row of two or more cells, as in
// a key/value list.
function hasHiddenTableName(lines) {
  let inTable = false;
  for (let index = 0; index < lines.length; index += 1) {
    const line = lines[index];
    if (!line.includes("|")) {
      inTable = false;
      continue;
    }
    const cells = tableCells(line);
    if (cells.every(isSeparatorCell)) {
      inTable = true;
      if (index > 0 && tableCells(lines[index - 1]).some(isHiddenCell))
        return true;
    } else if (
      (inTable || /^[\s>]*\|/.test(line)) &&
      cells.length > 1 &&
      isHiddenCell(cells[0])
    ) {
      return true;
    }
  }
  return false;
}

// The same cells of an HTML table or description list: every <th> and <dt>,
// and the first cell of each <tr>. A cell ends at the next cell, row or
// table tag, so an omitted closing tag still ends it.
const TAG_END = `(?=[\\s/>])${TAG_BODY}>`;
const CELL_END =
  "(?=<\\/?(?:t[dhr]|d[dlt]|table|thead|tbody|tfoot)(?=[\\s/>])|$)";
const HTML_NAME_CELLS = [
  new RegExp(`<(?:th|dt)${TAG_END}([\\s\\S]*?)${CELL_END}`, "gi"),
  new RegExp(`<tr${TAG_END}\\s*<t[dh]${TAG_END}([\\s\\S]*?)${CELL_END}`, "gi"),
];

// Comments are not content; an unclosed comment runs to the end.
function withoutHtmlComments(text) {
  let kept = "";
  let at = 0;
  for (let open = text.indexOf("<!--"); open >= 0; ) {
    kept += `${text.slice(at, open)} `;
    const close = text.indexOf("-->", open + 4);
    at = close < 0 ? text.length : close + 3;
    open = close < 0 ? -1 : text.indexOf("<!--", at);
  }
  return kept + text.slice(at);
}

function hasHiddenHtmlName(text) {
  if (!text.includes("<")) return false;
  const html = withoutHtmlComments(text);
  return HTML_NAME_CELLS.some((pattern) => {
    for (const [, cell] of html.matchAll(pattern)) {
      if (isHiddenCell(cell)) return true;
    }
    return false;
  });
}

function visibleResultEntries(value) {
  return Object.entries(value).filter(([key]) => !isHiddenResultField(key));
}

const RESULT_TEXT_LIMIT = 64 * 1024;
const RESULT_DEPTH_LIMIT = 48;
const HIDDEN_RESULT_TEXT =
  "[Result text omitted: contains a sensitive field name.]";

// Do not interpret undecodable or oversized text as JSON. In addition to the
// gateway's redaction, withhold opaque text containing a sensitive-looking
// header or JSON field, where we cannot safely remove just the field's value.
function safeResultText(text) {
  for (const [, name] of text.matchAll(/^[ \t]*([\w][\w.[\] -]*):/gm)) {
    if (isHiddenResultField(name)) return HIDDEN_RESULT_TEXT;
  }
  const lines = text.split("\n");
  for (const line of lines) {
    for (const separator of [":", "="]) {
      const name = lineFieldName(line, separator);
      if (name && isHiddenResultField(name)) return HIDDEN_RESULT_TEXT;
    }
  }
  if (hasHiddenTableName(lines) || hasHiddenHtmlName(text))
    return HIDDEN_RESULT_TEXT;
  const colon = /\s*:/y;
  // Scan quoted names once, skipping escapes, without parsing an opaque body.
  for (let start = text.indexOf('"'); start >= 0; ) {
    let end = start + 1;
    for (; end < text.length && text[end] !== '"'; end += 1) {
      if (text[end] === "\\") end += 1;
    }
    if (end >= text.length) break;
    colon.lastIndex = end + 1;
    if (colon.test(text)) {
      const name = text.slice(start + 1, end);
      if (name.includes("\\") || isHiddenResultField(name))
        return HIDDEN_RESULT_TEXT;
    }
    start = text.indexOf('"', end + 1);
  }
  return text;
}

function redactResult(value, depth = 0) {
  if (typeof value === "string") return safeResultText(value);
  if (!Array.isArray(value) && !isRecord(value)) return value;
  if (depth >= RESULT_DEPTH_LIMIT) return "[Nested result omitted.]";
  if (Array.isArray(value))
    return value.map((entry) => redactResult(entry, depth + 1));
  // The gateway's truncated log contains only the start of a serialized
  // result. Its incomplete prefix may cut through a field or an encoded MCP
  // text part, so show the truncation metadata but not the prefix itself.
  const truncated =
    value.truncated === true &&
    Number.isSafeInteger(value.original_bytes) &&
    typeof value.prefix === "string";
  return Object.fromEntries(
    visibleResultEntries(value)
      .filter(([key]) => !truncated || key !== "prefix")
      .map(([key, field]) => [key, redactResult(field, depth + 1)]),
  );
}

function decodeResultText(text) {
  if (text.length <= RESULT_TEXT_LIMIT) {
    let parsed;
    try {
      parsed = JSON.parse(text);
    } catch {
      return { value: safeResultText(text), parsed: false };
    }
    return { value: redactResult(parsed), parsed: true };
  }
  return { value: safeResultText(text), parsed: false };
}

function parseResultText(text) {
  return typeof text === "string" ? decodeResultText(text).value : undefined;
}

const textPart = (part) =>
  (part?.type == null || part.type === "text") &&
  typeof part?.text === "string";

export function firstResultText(result) {
  if (typeof result === "string") return parseResultText(result);
  const part = result?.content?.[0];
  return textPart(part) ? parseResultText(part.text) : undefined;
}

function formatResultText(text) {
  const decoded = decodeResultText(text);
  return decoded.parsed
    ? JSON.stringify(decoded.value, null, 2)
    : decoded.value;
}

// Each MCP part stands on its own: JSON is formatted, plain text stays text.
export function resultText(response) {
  const parts = Array.isArray(response?.content) ? response.content : [];
  return parts
    .map((part) =>
      textPart(part)
        ? formatResultText(part.text)
        : JSON.stringify(redactResult(part), null, 2),
    )
    .join("\n\n");
}

// Keep the payload at the top of the disclosure and show the remaining
// recorded fields separately so they never reintroduce the escaped text.
export function rawResultParts(result) {
  if (Array.isArray(result?.content) && result.content.length) {
    const { content, ...envelope } = result;
    const partMetadata = content.flatMap((part, index) => {
      if (!textPart(part)) return [];
      const fields = visibleResultEntries(part).filter(
        ([key]) => key !== "text" && key !== "type",
      );
      return fields.length
        ? [{ item: index + 1, fields: Object.fromEntries(fields) }]
        : [];
    });
    if (partMetadata.length) envelope.content = partMetadata;
    const metadata = redactResult(envelope);
    return {
      text: resultText(result),
      metadata: Object.keys(metadata).length ? metadata : undefined,
    };
  }
  return {
    text:
      typeof result === "string"
        ? formatResultText(result)
        : JSON.stringify(redactResult(result), null, 2),
  };
}

function resultValue(response) {
  if (!Array.isArray(response?.content) || response.content.length !== 1)
    return null;
  const value = firstResultText(response);
  return Array.isArray(value) || isRecord(value) ? value : null;
}

export function resultCellText(value) {
  if (Array.isArray(value))
    return `${value.length} ${value.length === 1 ? "item" : "items"}`;
  if (isRecord(value)) {
    const count = visibleResultEntries(value).length;
    return `${count} ${count === 1 ? "field" : "fields"}`;
  }
  return value == null ? "—" : String(value);
}

export function resultFields(value) {
  const array = Array.isArray(value);
  return visibleResultEntries(value).map(([key, field]) => ({
    key,
    label: array ? `Item ${Number(key) + 1}` : columnLabel(key),
    rawName: array ? undefined : key,
    value: field,
  }));
}

function connectionItems(connection, rawName) {
  if (Array.isArray(connection?.nodes)) {
    return {
      rawName,
      items: connection.nodes,
      path: ["data", rawName, "nodes"],
    };
  }
  const edges = connection?.edges;
  if (
    Array.isArray(edges) &&
    edges.every((item) => item == null || Object.hasOwn(item, "node"))
  ) {
    return {
      rawName,
      items: edges.map((edge) => edge?.node ?? null),
      path: ["data", rawName, "edges"],
    };
  }
  return null;
}

function mainItems(value, toolName) {
  if (Array.isArray(value)) return { items: value };
  if (!isRecord(value)) return null;
  if (isRecord(value.data)) {
    const connections = visibleResultEntries(value.data)
      .map(([rawName, connection]) => connectionItems(connection, rawName))
      .filter(Boolean);
    if (connections.length === 1) return connections[0];
  }

  // Some APIs include related collections alongside the requested resource.
  // Prefer the named resource when the tool and answer identify it, otherwise
  // accept a single array or the only collection with records in it.
  const entries = visibleResultEntries(value);
  const resource = /^(?:list|get)[_\s-]+(.+)$/i.exec(
    toolName.split("__").pop(),
  )?.[1];
  const named =
    resource &&
    entries.find(([key]) => compactKey(key) === compactKey(resource));
  if (named && (Array.isArray(named[1]) || isRecord(named[1]))) {
    const [rawName, items] = named;
    return Array.isArray(items) ? { rawName, items, path: [rawName] } : null;
  }
  const lists = entries.filter(([, field]) => Array.isArray(field));
  const candidates =
    lists.length === 1 ? lists : lists.filter(([, field]) => field.length);
  if (candidates.length !== 1) return null;
  const [[rawName, items]] = candidates;
  return { rawName, items, path: [rawName] };
}

// Keep other sections of the response reachable without rendering the main
// collection twice. Drop wrappers that would otherwise be left empty.
function withoutMainList(value, [head, ...tail]) {
  return Object.fromEntries(
    visibleResultEntries(value).flatMap(([key, field]) => {
      if (key !== head) return [[key, field]];
      if (!tail.length) return [];
      const rest = withoutMainList(field, tail);
      return Object.keys(rest).length ? [[key, rest]] : [];
    }),
  );
}

// A compact preview of the main list, with scalar fields first and nested
// values filling any remaining columns. The original field order is kept
// within each group.
const MAX_COLUMNS = 4;
function resultList(value, toolName) {
  const source = mainItems(value, toolName);
  if (!source) return null;
  const { rawName, items: list, path } = source;
  const items = list.map((item) =>
    isRecord(item) && Object.keys(item).length ? item : { value: item },
  );
  const simple = new Set();
  const nested = new Set();
  for (const item of items) {
    for (const [key, value] of visibleResultEntries(item)) {
      (Array.isArray(value) || isRecord(value) ? nested : simple).add(key);
    }
  }
  const columns = [...new Set([...simple, ...nested])].slice(0, MAX_COLUMNS);
  return columns.length || !items.length
    ? { items, columns, rawName, path }
    : {
        items: list.map((value) => ({ value })),
        columns: ["value"],
        rawName,
        path,
      };
}

function graphQLErrorMessages(value, toolName) {
  if (!Array.isArray(value?.errors) || !value.errors.length) return null;
  // Recognize a GraphQL tool or the standard response envelope, including
  // request errors that carry no data at all.
  if (
    !/graphql/i.test(toolName) &&
    !Object.keys(value).every((key) =>
      ["data", "errors", "extensions"].includes(key),
    )
  )
    return null;
  return value.errors.flatMap((error) => {
    const message = error?.message;
    return typeof message === "string" && message.trim() ? [message] : [];
  });
}

export function resultPreview(response, toolName = "") {
  const value = resultValue(response);
  const queryErrors = graphQLErrorMessages(value, toolName);
  // Error entries are not result rows. Read the data without considering
  // the errors array or other error metadata as candidate collections.
  const payload = queryErrors ? { data: value.data } : value;
  const list = resultList(payload, toolName);
  let fields = list || queryErrors ? null : value;
  if (list?.path) {
    const otherGroups = Object.entries(
      withoutMainList(payload, list.path),
    ).filter(([, field]) => Array.isArray(field) || isRecord(field));
    if (otherGroups.length) fields = Object.fromEntries(otherGroups);
  }
  return { list, fields, queryErrors };
}

// A result column's key as a heading: "created_at" reads "Created at",
// "isDisabled" "Is disabled", "id" "ID". Words are split at underscores,
// hyphens, dots, spaces and lower-to-upper case changes; a known short form
// (ID, URL, API, ...) stays in capitals.
const ACRONYMS = new Set([
  "id",
  "ids",
  "url",
  "uri",
  "api",
  "ip",
  "dns",
  "gid",
  "smtp",
  "http",
  "https",
  "uuid",
  "sku",
]);
const DATE_LABELS = new Map([
  ["cdate", "Created"],
  ["udate", "Updated"],
  ["mdate", "Modified"],
]);
export function columnLabel(key) {
  const dateLabel = DATE_LABELS.get(String(key ?? "").toLowerCase());
  if (dateLabel) return dateLabel;
  const words = String(key ?? "")
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .replace(/([A-Z]+)([A-Z][a-z])/g, "$1 $2")
    .split(/[\s_.-]+/)
    .filter(Boolean);
  if (words.length === 0) return String(key ?? "");
  return words
    .map((word, index) => {
      const lower = word.toLowerCase();
      if (ACRONYMS.has(lower))
        return lower === "ids" ? "IDs" : word.toUpperCase();
      return index === 0 ? capitalized(lower) : lower;
    })
    .join(" ");
}

// Why a run failed, in plain words and without the transport's detail.
export function runFailure(error, toolName) {
  const raw =
    typeof error === "string"
      ? error
      : (typeof error?.message === "string" && error.message) ||
        (typeof error?.code === "string" && error.code) ||
        "";
  const reason = raw.trim().replace(/\s+/g, " ");
  const lead = `${toolName} did not run.`;
  if (!reason) return `${lead} The gateway gave no reason; try again.`;
  const sentence = /[.!?]$/.test(reason) ? reason : `${reason}.`;
  return `${lead} ${sentence.charAt(0).toUpperCase()}${sentence.slice(1)}`;
}

// A tool's access as the Try a tool picker shows it: Blocked when the
// gateway refuses it, Needs approval when a call waits for an Owner or
// Admin, else Read or Write by what the tool does, else Allowed when that is
// not known. `listed` is the tool on the app's server card (the access its
// virtual server stores), `discovered` the tool listed by the person's
// account, `declared` the catalog tool, and `annotations` the MCP hints.
// Null when none of them says anything.
export const TOOL_ACCESS = {
  read: { label: "Read", tone: "healthy" },
  write: { label: "Write", tone: "pending" },
  allowed: { label: "Allowed", tone: "healthy" },
  approval: { label: "Needs approval", tone: "warning" },
  blocked: { label: "Blocked", tone: "neutral" },
};

function accessKind(rule, readOnly, writes) {
  if (rule) {
    if (!toolRuns(rule)) return "blocked";
    if ((rule.access || rule.reason) === "approval_required") return "approval";
  }
  if (writes) return "write";
  if (readOnly) return "read";
  return rule ? "allowed" : null;
}

// A tool discovered on an account can describe what it does without carrying
// a gateway policy. That metadata is not a rule denying access.
const hasAccessRule = (entry) =>
  Boolean(entry?.access || entry?.gateway_posture);

export function toolAccess({ listed, declared, discovered, annotations } = {}) {
  const hints =
    annotations && typeof annotations === "object" ? annotations : {};
  const destructive =
    (discovered?.destructive ?? declared?.destructive) === true ||
    hints.destructiveHint === true;
  const readHint =
    discovered?.read_only ?? declared?.read_only ?? hints.readOnlyHint;
  // A read-only hint on a tool named for a write verb (create_issue) is
  // overruled, as in the drawer's tool list (catalog-model toolAccess).
  const mislabelled =
    readHint === true &&
    isWriteVerbTool(listed?.name ?? discovered?.name ?? declared?.name);
  const readOnly = !destructive && readHint === true && !mislabelled;
  const writes = destructive || readHint === false || mislabelled;
  // Keep each policy with its reason. Metadata from the account must not
  // replace the approval reason on a separate catalog rule.
  const rule = [listed, discovered, declared].find(hasAccessRule);
  const kind = accessKind(rule, readOnly, writes);
  if (!kind) return null;
  return { kind, ...TOOL_ACCESS[kind], destructive };
}

// What to tell someone about to run a tool that changes data or waits for an
// approval, or null for a tool that only reads or is not known to do either.
export function runCaution(access, toolLabel, appName) {
  if (!access) return null;
  const approval = access.kind === "approval";
  const asks = "the gateway asks for an approval before it runs";
  if (access.destructive) {
    const what = `${toolLabel} can delete or overwrite data in ${appName || "the app"}`;
    return approval ? `${what}, and ${asks}.` : `${what}.`;
  }
  return approval ? `For ${toolLabel}, ${asks}.` : null;
}

const listOf = (names) =>
  names.length <= 1
    ? names.join("")
    : `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;

// Why Run waits: the required fields of the form still empty, as one short
// line ("Fill in text to run."), or null when every one has a value.
export function missingRequired(fields, values) {
  const empty = (fields || []).filter((field) => {
    if (!field.required || field.kind === "boolean") return false;
    const raw = values?.[field.name];
    return typeof raw !== "string" || raw.trim() === "";
  });
  if (!empty.length) return null;
  return `Fill in ${listOf(empty.map((field) => field.label))} to run.`;
}

// The form and JSON paths report the same field problems on schemas the form
// supports. A JSON-only schema keeps its full object rather than coercing it.
export function validateToolArguments(fields, { values, json } = {}) {
  if (json === undefined) return buildArguments(fields || [], values || {});
  let args;
  try {
    args = JSON.parse(json);
  } catch {
    return { error: "Fix the JSON and try again." };
  }
  if (!args || typeof args !== "object" || Array.isArray(args)) {
    return { error: "The arguments must be a JSON object." };
  }
  const problems = {};
  for (const field of fields || []) {
    if (!Object.hasOwn(args, field.name)) {
      if (field.required) problems[field.name] = "This is required.";
      continue;
    }
    const value = args[field.name];
    if (field.kind === "enum" && !field.options.includes(value))
      problems[field.name] = "Choose one of the options.";
    if (field.kind === "string" && typeof value !== "string")
      problems[field.name] = "Enter text.";
    if (field.kind === "boolean" && typeof value !== "boolean")
      problems[field.name] = "Choose true or false.";
    if (field.kind === "number" && !Number.isFinite(value))
      problems[field.name] = "Enter a number.";
    if (field.kind === "integer" && !Number.isInteger(value))
      problems[field.name] = "Enter a whole number.";
    if (
      field.kind === "string" &&
      field.required &&
      typeof value === "string" &&
      !value.trim()
    )
      problems[field.name] = "This is required.";
  }
  return { args, problems };
}

// The affirmative tool payload, not the enclosing gateway test receipt.
export function toolAnswer(response) {
  const content = response?.content;
  if (
    response?.is_error !== false ||
    response.error ||
    !Array.isArray(content) ||
    content.some(
      (part) =>
        !part ||
        Array.isArray(part) ||
        typeof part.type !== "string" ||
        ["text", "data", "mimeType"].some(
          (key) => Object.hasOwn(part, key) && typeof part[key] !== "string",
        ),
    )
  )
    return null;
  return {
    text: resultText({ content }),
    raw: JSON.stringify(content, null, 2),
  };
}

export function toolRunAvailability({ canRun, ...facts } = {}) {
  if (!canRun) return "no_runner";
  if (![facts.listed, facts.discovered, facts.declared].some(hasAccessRule))
    return "policy_unknown";
  const { kind } = toolAccess(facts);
  return ["blocked", "approval"].includes(kind) ? kind : "available";
}

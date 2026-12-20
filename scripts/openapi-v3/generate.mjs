import { createHash } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import parser from "@apidevtools/swagger-parser";
import swagger from "swagger2openapi";

export const swaggerPath = new URL(
  "../../api_contracts/openapi/swagger.json",
  import.meta.url,
);
// Generated, not committed (see .gitignore). CI publishes it as an artifact.
export const outputPath = new URL("openapi.json", swaggerPath);

function walk(node, visit) {
  if (!node || typeof node !== "object") return;
  visit(node);
  for (const child of Object.values(node)) walk(child, visit);
}

// Use only exact matches. Short, content-derived component names keep the
// generated contract compact without renumbering unrelated components when an
// endpoint changes.
function share(doc, kind, containers) {
  const groups = new Map();
  for (const container of containers) {
    for (const [key, value] of Object.entries(container ?? {})) {
      if (value.$ref) continue;
      const json = JSON.stringify(value);
      if (!groups.has(json)) groups.set(json, []);
      groups.get(json).push([container, key]);
    }
  }
  for (const [json, uses] of groups) {
    if (uses.length < 2) continue;
    const name =
      "S" + createHash("sha256").update(json).digest("hex").slice(0, 8);
    const ref = { $ref: "#/components/" + kind + "/" + name };
    if (
      (json.length - JSON.stringify(ref).length) * uses.length <=
      json.length + name.length + 4
    )
      continue;
    const table = (doc.components[kind] ??= {});
    if (Object.hasOwn(table, name))
      throw Error("Component name collision: " + name);
    table[name] = JSON.parse(json);
    for (const [container, key] of uses) container[key] = ref;
  }
}

function compact(doc, ops) {
  const responses = ops.map((o) => o.responses);
  // Keep complex response models in schemas. oapi-codegen cannot emit
  // nested enum types inside reusable Response Objects.
  const media = responses
    .flatMap((r) => Object.values(r))
    .flatMap((r) => Object.values(r.content ?? {}));
  const schemas = Object.values(doc.components.schemas ?? {});
  share(
    doc,
    "schemas",
    schemas.map((s) => s.properties),
  );
  for (const m of media) {
    const s = m.schema;
    if (!s || s.$ref || !s.properties) continue;
    const name =
      "Body" +
      createHash("sha256").update(JSON.stringify(s)).digest("hex").slice(0, 12);
    const table = (doc.components.schemas ??= {});
    if (table[name] && JSON.stringify(table[name]) !== JSON.stringify(s))
      throw Error("Schema collision: " + name);
    table[name] = s;
    m.schema = { $ref: "#/components/schemas/" + name };
  }
  share(doc, "responses", responses);
  share(
    doc,
    "parameters",
    [...Object.values(doc.paths), ...ops].map((o) => o.parameters),
  );
}

// drf-yasg represents these unions with object placeholders. Keep the
// extensions for existing consumers and describe their wire types in 3.0.
function normalize(schema) {
  if (schema.nullable === true && schema.enum && !schema.enum.includes(null))
    schema.enum.push(null);
  if (schema["x-json-value"] === true) {
    delete schema.type;
    delete schema.nullable;
    schema.oneOf = [
      { type: "string", nullable: true },
      { type: "number" },
      { type: "boolean" },
      { type: "array", items: { description: "Any JSON array element." } },
      { type: "object" },
    ];
    return;
  }
  if (
    schema["x-string-or-array"] === true ||
    schema["x-string-or-object"] === true
  ) {
    const branch = schema["x-string-or-array"]
      ? { type: "array", items: { description: "Any JSON array element." } }
      : { type: "object" };
    for (const k of ["properties", "required", "additionalProperties"]) {
      if (Object.hasOwn(schema, k)) {
        branch[k] = schema[k];
        delete schema[k];
      }
    }
    delete schema.type;
    schema.oneOf = [
      { type: "string", ...(schema.nullable ? { nullable: true } : {}) },
      branch,
    ];
    delete schema.nullable;
    return;
  }

  if (schema.nullable !== true) return;
  // Skills error details use a Swagger string placeholder for a union of
  // strings and referenced objects. Keeping it would exclude every object.
  if (
    schema.type === "string" &&
    schema.anyOf?.some((b) => b.type === "string") &&
    schema.anyOf.some(
      (b) => b.$ref === "#/components/schemas/SkillsHubConflictDetail",
    )
  )
    delete schema.type;

  // OpenAPI 3.0 nullable only extends a sibling type. It cannot override a
  // referenced model or a composition. Keep the original non-null constraint
  // intact and allow null at this use site only.
  const key = ["allOf", "oneOf", "anyOf"].find((k) => Array.isArray(schema[k]));
  if (!key) return;
  const original = schema[key];
  delete schema[key];
  if (!schema.type) delete schema.nullable;
  // OAS 3.0 has no null type. Accept object or null, then exclude objects.
  const nullOnly = { type: "object", nullable: true, not: { type: "object" } };
  schema.anyOf =
    key === "anyOf" ? [...original, nullOnly] : [{ [key]: original }, nullOnly];
}

function compatibility(doc) {
  const s = doc.components.schemas ?? {};
  // JSON Schema implications in the attachment import declaration. In 3.0,
  // A implies B is expressed as (not A) or B.
  const upload = s.AttachmentImportRequest?.oneOf?.[0].properties?.upload;
  if (upload?.dependentRequired) {
    for (const rule of upload.allOf) {
      if (rule.if && rule.then && !rule.else) {
        rule.anyOf = [{ not: rule.if }, rule.then];
        delete rule.if;
        delete rule.then;
      }
    }
    for (const [field, required] of Object.entries(upload.dependentRequired)) {
      upload.allOf.push({
        anyOf: [{ not: { required: [field] } }, { required }],
      });
    }
    delete upload.dependentRequired;
  }
  // These names appear in security requirements but are absent from yasg's
  // global definitions. All three authenticators read Authorization: Bearer.
  const ids = new Set(),
    ops = [];
  for (const item of Object.values(doc.paths)) {
    for (const [method, op] of Object.entries(item)) {
      if (!/^(get|put|post|delete|patch|options|head)$/u.test(method)) continue;
      ops.push(op);
      for (const req of op.security ?? doc.security ?? []) {
        for (const name of Object.keys(req)) {
          const schemes = (doc.components.securitySchemes ??= {});
          if (
            [
              "GatewayAdminBearer",
              "StaffBearer",
              "LedgerServiceCredential",
            ].includes(name)
          )
            schemes[name] ??= { type: "http", scheme: "bearer" };
          if (!Object.hasOwn(schemes, name))
            throw Error("Unknown security scheme: " + name);
        }
      }
      // OAS requires unique identifiers. Leave the first declaration intact
      // and retain the source ID on the second for catalog lookups.
      if (op.operationId && ids.has(op.operationId)) {
        op["x-original-operationId"] = op.operationId;
        op.operationId += "_alt";
        if (ids.has(op.operationId))
          throw Error("Duplicate operationId: " + op.operationId);
      }
      ids.add(op.operationId);
      for (const p of op.parameters ?? [])
        if (p.schema && typeof p["x-nullable"] === "boolean")
          p.schema.nullable = p["x-nullable"];
    }
  }
  // Reusable request bodies with inline enums need a named Go model.
  const pair =
    doc.components.requestBodies?.[
      "model-hub_experiments_v2_pairwise_createData"
    ]?.content["application/json"]?.schema.properties;
  if (pair?.winner?.enum) {
    if (s.PairwiseWinner) throw Error("Duplicate PairwiseWinner");
    s.PairwiseWinner = pair.winner;
    pair.winner = { $ref: "#/components/schemas/PairwiseWinner" };
  }
  compact(doc, ops);
}

export async function convert(text) {
  // Keep int64 bounds exact through the converter's JSON copies. If two
  // different literals round to the same Number, sharing them is unsafe.
  const integers = new Map();
  const input = JSON.parse(text, (_, value, context) => {
    if (Number.isInteger(value) && !Number.isSafeInteger(value)) {
      const literal = context.source;
      if (integers.has(value) && integers.get(value) !== literal)
        throw Error("Ambiguous integer precision: " + literal);
      integers.set(value, literal);
    }
    return value;
  });
  if (input.swagger !== "2.0" || !input.paths)
    throw Error("Expected Swagger 2.0");
  const src = structuredClone(input);
  walk(src, (node) => {
    if (typeof node.$ref === "string" && !node.$ref.startsWith("#/"))
      throw Error("External reference: " + node.$ref);
  });
  const { openapi: doc } = await swagger.convertObj(src, {});
  // swagger2openapi strips null members of object-valued definition defaults.
  for (const [name, schema] of Object.entries(input.definitions ?? {})) {
    if (schema.default && typeof schema.default === "object")
      doc.components.schemas[name].default = schema.default;
  }
  walk(doc, normalize);
  compatibility(doc);
  if (!/^3\.0\.\d+$/u.test(doc.openapi)) throw Error("Expected OpenAPI 3.0");
  // The validator dereferences in place. Serialize the portable document first.
  const bytes =
    JSON.stringify(doc, (_, value) =>
      integers.has(value) ? JSON.rawJSON(integers.get(value)) : value,
    ) + "\n";
  await parser.validate(doc, { resolve: { external: false } });
  return bytes;
}

export function check(expected, actual) {
  if (expected !== actual)
    throw Error("OpenAPI 3.0 conversion is not byte stable for the same input");
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const text = readFileSync(swaggerPath, "utf8");
  const bytes = await convert(text);
  // --check converts twice and compares without writing: the output is
  // derived from swagger.json and never committed, so there is nothing to diff.
  if (process.argv.includes("--check")) check(bytes, await convert(text));
  else writeFileSync(outputPath, bytes);
  console.log(
    "Validated OpenAPI 3.0 and local references:",
    Buffer.byteLength(bytes),
    "bytes",
  );
}

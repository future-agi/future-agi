import { readFileSync } from "node:fs";
import { join } from "node:path";
import process from "node:process";
import vm from "node:vm";
import ts from "typescript";
import * as zod from "zod";
import { describe, expect, it } from "vitest";
import operationSchema from "./fixtures/dataset-version-operation-schema.json";
import {
  invalidOperations,
  preservedOperations,
} from "./fixtures/dataset-version-operations";

// Like the existing generator helper tests, load only pure functions. Never
// import the generator: its module body runs Orval and writes generated files.
const source = readFileSync(
  // Vitest's jsdom transform can expose import.meta.url as an HTTP URL.
  join(process.cwd(), "scripts/generate-openapi-client.mjs"),
  "utf8",
);
function repairs() {
  const start = source.indexOf("// BEGIN structural contract repairs");
  const end = source.indexOf("// END structural contract repairs", start);
  expect(start).toBeGreaterThanOrEqual(0);
  expect(end).toBeGreaterThan(start);
  return vm.runInNewContext(
    source.slice(start, end) +
      "\n({ repairDatasetSnapshotZod: (source) => " +
      "repairDatasetSnapshotZod(source, operationSchema)," +
      "repairDatasetSnapshotTypes: (source) => " +
      "repairDatasetSnapshotTypes(source, operationSchema)," +
      " repairGeneratedIndexSignatures });",
    { ts, operationSchema },
    { timeout: 1000 },
  );
}

const jsonValueSchema = zod.lazy(() =>
  zod.union([
    zod.string(),
    zod.number(),
    zod.boolean(),
    zod.null(),
    zod.array(jsonValueSchema),
    zod.record(jsonValueSchema),
  ]),
);

// Model the pre-repair Orval syntax, including dropped vendor nullability.
// The pinned fixture is the complete enriched operation schema, not a record.
function operationZod(schema) {
  if (schema["x-json-value"]) return "zod.unknown()";
  if (schema.enum) {
    return schema.enum.length === 1
      ? `zod.literal(${JSON.stringify(schema.enum[0])})`
      : `zod.enum(${JSON.stringify(schema.enum)})`;
  }
  if (schema.type === "string") {
    return (
      "zod.string()" +
      (schema.format === "uuid" ? ".uuid()" : "") +
      (schema.minLength !== undefined ? `.min(${schema.minLength})` : "") +
      (schema.maxLength !== undefined ? `.max(${schema.maxLength})` : "")
    );
  }
  if (schema.type === "array")
    return `zod.array(${operationZod(schema.items)})`;
  if (schema.properties) {
    const properties = Object.entries(schema.properties).map(
      ([name, property]) => {
        const suffix = Object.hasOwn(property, "default")
          ? `.default(${JSON.stringify(property.default)})`
          : !schema.required?.includes(name)
            ? ".optional()"
            : "";
        return `${JSON.stringify(name)}: ${operationZod(property)}${suffix}`;
      },
    );
    return `zod.object({${properties.join(",\n")}})`;
  }
  return schema.additionalProperties
    ? `zod.record(zod.string(), ${operationZod(schema.additionalProperties)})`
    : "zod.object({}).passthrough()";
}

function operationType(schema) {
  if (schema["x-json-value"]) return "unknown";
  if (schema.enum)
    return schema.enum.map((value) => JSON.stringify(value)).join(" | ");
  if (schema.type === "string") return "string";
  if (schema.type === "array") return `(${operationType(schema.items)})[]`;
  if (schema.properties) {
    return (
      "{ " +
      Object.entries(schema.properties)
        .map(
          ([name, property]) =>
            `${JSON.stringify(name)}${schema.required?.includes(name) ? "" : "?"}: ${operationType(property)}`,
        )
        .join("; ") +
      " }"
    );
  }
  return "{ [key: string]: unknown }";
}

function fixture(hoisted) {
  const json = "zod.object({}).passthrough()";
  const uuid = hoisted
    ? "zod.union([zod.string().uuid(), zod.null()])"
    : "zod.string().uuid()";
  const item = `zod.object({
    input: ${json}.describe('Any non-null JSON value; nested nulls are allowed.'),
    expected: ${json}.optional().describe('Any valid JSON value.'),
    metadata: zod.record(zod.string(), ${json}).optional(),
    example_id: zod.string().uuid().optional(),
    external_id: zod.string().max(500).optional(),
    source_trace_id: zod.string().max(255).optional(),
    source_span_id: zod.string().max(255).optional(),
    legacy_row_id: zod.string().uuid().optional()
  })`;
  const snapshot = `zod.object({
    items: zod.array(${hoisted ? "SnapshotItem" : item}).max(itemLimit),
    parent_version_id: ${uuid}.optional(),
    description: zod.string().optional(),
    metadata: zod.record(zod.string(), ${json}).optional(),
    source_revision: zod.string().max(renamedRevisionLimit).optional()
  })`;
  const operation = operationZod(operationSchema);
  const operations = `zod.object({
    base_version_id: ${uuid},
    description: zod.string().optional(),
    tag: zod.string().min(1).optional(),
    operations: zod.array(${hoisted ? "Operation" : operation}).max(operationLimit)
  })`;
  const restore = `zod.object({
    base_version_id: ${uuid},
    description: zod.string().optional(),
    tag: zod.string().min(1).optional(),
    restore_from: ${json}
  })`;
  return `export const renamedRevisionLimit = 255;
export const itemLimit = 10000;
export const operationLimit = 10000;
${
  hoisted
    ? `export const Operation = ${operation};
export const SnapshotItem = ${item};
export const SnapshotBranch = ${snapshot};
export const OperationsBranch = ${operations};
export const RestoreBranch = ${restore};`
    : ""
}
export const DatasetVersionsCreateBody = zod.union([
  ${hoisted ? "SnapshotBranch, OperationsBranch, RestoreBranch" : [snapshot, operations, restore].join(",\n")}
]);
export const Unrelated = zod.object({ input: zod.string().optional() });
`;
}

function schema(output) {
  const compiled = ts.transpileModule(output, {
    compilerOptions: { module: ts.ModuleKind.CommonJS },
  }).outputText;
  const context = { exports: {}, zod, jsonValueSchema };
  vm.runInNewContext(compiled, context, { timeout: 1000 });
  return context.exports.DatasetVersionsCreateBody;
}

const preserved = [
  {
    items: [
      {
        input: { nested: [null, "answer", 42, false] },
        expected: null,
        metadata: { score: 42, detail: [null] },
        example_id: null,
        external_id: null,
        source_trace_id: null,
        source_span_id: null,
        legacy_row_id: null,
      },
    ],
    parent_version_id: null,
    metadata: { nested: [null, false] },
    source_revision: "",
  },
  { items: [{ input: false }] },
  {
    base_version_id: null,
    operations: [{ op: "update_cell", value: [null, 42] }],
  },
  { base_version_id: null, restore_from: { version: 1, nested: null } },
];

describe.each([false, true])("snapshot hoisted branches %s", (hoisted) => {
  it("preserves every field in the three closed alternatives", () => {
    const input = fixture(hoisted);
    const output = repairs().repairDatasetSnapshotZod(input);
    const parsed = schema(output);
    for (const data of preserved) expect(parsed.parse(data)).toEqual(data);
    expect(output.slice(output.indexOf("export const Unrelated"))).toBe(
      input.slice(input.indexOf("export const Unrelated")),
    );
    for (const data of [
      {},
      { items: [{}] },
      { items: [{ input: null }] },
      { items: [{ input: false, unknown: true }] },
      { items: [], unknown: true },
      { base_version_id: null },
      { operations: [] },
      { restore_from: 1 },
      { base_version_id: null, restore_from: null },
      { base_version_id: null, operations: [], restore_from: 1 },
      { base_version_id: null, operations: [], metadata: {} },
      { items: [], base_version_id: null, operations: [] },
      { base_version_id: null, restore_from: 1, unknown: true },
    ]) {
      expect(parsed.safeParse(data).success).toBe(false);
    }
  });

  it.each(invalidOperations)("rejects malformed operation %j", (operation) => {
    const parsed = schema(repairs().repairDatasetSnapshotZod(fixture(hoisted)));
    expect(
      parsed.safeParse({ base_version_id: null, operations: [operation] })
        .success,
    ).toBe(false);
  });

  it.each(preservedOperations)("preserves typed operation %j", (operation) => {
    const parsed = schema(repairs().repairDatasetSnapshotZod(fixture(hoisted)));
    const data = { base_version_id: null, operations: [operation] };
    expect(parsed.parse(data)).toEqual(data);
  });

  it.each([
    ['"op": zod.enum', '"missing_op": zod.enum'],
    ['"add_row","update_cell"', '"unknown","update_cell"'],
    ['"description_hint": zod.string()', '"description_hint": zod.number()'],
    [
      '"row_ids": zod.array(zod.string())',
      '"row_ids": zod.array(zod.number())',
    ],
    ["legacy_row_id", "missing_id"],
    ["source_revision:", "missing_revision:"],
    ["input:", "missing_input:"],
    ["itemLimit = 10000", "itemLimit = 9999"],
    ["operationLimit = 10000", "operationLimit = 10001"],
    [".max(itemLimit)", ".max(itemLimit).optional()"],
    [
      "restore_from: zod.object({}).passthrough()",
      "restore_from: zod.object({}).passthrough().optional()",
    ],
    ["export const DatasetVersionsCreateBody =", "export const OtherBody ="],
  ])("fails closed when the %s anchor changes", (anchor, replacement) => {
    const input = fixture(hoisted);
    expect(input.includes(anchor)).toBe(true);
    expect(() =>
      repairs().repairDatasetSnapshotZod(input.replace(anchor, replacement)),
    ).toThrow(/Contract post-processing failed/);
  });
});

it("normalizes snapshot unions and refs before generation", () => {
  const ast = ts.createSourceFile(
    "generator.mjs",
    source,
    ts.ScriptTarget.Latest,
    true,
  );
  const functions = [
    "normalizeHostStatusSchema",
    "normalizeHostStatusSpec",
  ].map((name) => {
    const node = ast.statements.find(
      (statement) => statement.name?.text === name,
    );
    expect(node).toBeDefined();
    return node.getText(ast);
  });
  const normalize = vm.runInNewContext(
    functions.join("\n") + "\nnormalizeHostStatusSpec;",
  );
  const normalized = normalize({
    components: {
      schemas: {
        DatasetVersionCreate: {
          type: "object",
          properties: { obsolete: { type: "string" } },
          "x-oneOf": [
            {
              type: "object",
              required: ["items"],
              properties: {
                items: {
                  type: "array",
                  items: { $ref: "#/definitions/DatasetVersionItemCreate" },
                },
                parent_version_id: { type: "string", "x-nullable": true },
              },
            },
          ],
        },
      },
    },
  }).components.schemas.DatasetVersionCreate;
  expect(normalized.properties).toBeUndefined();
  expect(normalized.oneOf[0].required).toEqual(["items"]);
  expect(normalized.oneOf[0].properties).toEqual({
    items: {
      type: "array",
      items: { $ref: "#/components/schemas/DatasetVersionItemCreate" },
    },
    parent_version_id: { anyOf: [{ type: "string" }, { type: "null" }] },
  });
});

function diagnostics(input) {
  const file = "/contract-repair-fixture.ts";
  const options = { strict: true, noEmit: true, types: [], skipLibCheck: true };
  const host = ts.createCompilerHost(options);
  const original = host.getSourceFile;
  host.getSourceFile = (name, languageVersion, ...rest) =>
    name === file
      ? ts.createSourceFile(file, input, languageVersion, true)
      : original(name, languageVersion, ...rest);
  return ts
    .getPreEmitDiagnostics(ts.createProgram([file], options, host))
    .map((error) => error.code);
}

const snapshotTypes = `
type JsonValueApi = string | number | boolean | null | JsonValueApi[] | { [key: string]: JsonValueApi };
interface DatasetVersionItemCreateApi { input: Exclude<JsonValueApi, null> }
type RenamedMetadata = { [key: string]: { [key: string]: unknown } };
type Operation = ${operationType(operationSchema)};
type Explicit = { items: DatasetVersionItemCreateApi[]; parent_version_id?: string;
  description?: string; metadata?: RenamedMetadata; source_revision?: string };
type Changes = { base_version_id: string; description?: string; tag?: string; operations: Operation[] };
type Restore = { base_version_id: string; description?: string; tag?: string; restore_from: unknown };
export type DatasetVersionCreateApi = Explicit | Changes | Restore;
`;

it.each([false, true])("repairs snapshot types with hoisting %s", (hoisted) => {
  const ast = ts.createSourceFile(
    "fixture.ts",
    snapshotTypes,
    ts.ScriptTarget.Latest,
    true,
  );
  const inline = ["Explicit", "Changes", "Restore"].map((name) =>
    ast.statements.find((node) => node.name?.text === name).type.getText(ast),
  );
  const input = hoisted
    ? snapshotTypes
    : snapshotTypes.replace("Explicit | Changes | Restore", inline.join(" | "));
  const output = repairs().repairDatasetSnapshotTypes(input);
  expect(output).toContain(
    "type RenamedMetadata = { [key: string]: JsonValueApi }",
  );
  expect(output).toContain('"op": "add_row" | "update_cell"');
  expect(output).toContain('"value"?: JsonValueApi');
  expect(
    diagnostics(
      output +
        `
const snapshot: DatasetVersionCreateApi = { items: [{ input: false }], parent_version_id: null, metadata: { nested: [null, 42] } };
const changes: DatasetVersionCreateApi = { base_version_id: null, operations: [{ op: "update_cell", value: [null, false] }] };
const restore: DatasetVersionCreateApi = { base_version_id: null, restore_from: [null, 42] };
// @ts-expect-error A mode is required.
const empty: DatasetVersionCreateApi = {};
// @ts-expect-error The restore value is not top-level nullable.
const nullRestore: DatasetVersionCreateApi = { base_version_id: null, restore_from: null };
// @ts-expect-error Each operation requires its discriminator.
const noOp: DatasetVersionCreateApi = { base_version_id: null, operations: [{}] };
// @ts-expect-error Discriminators retain the closed vocabulary.
const invalidOp: DatasetVersionCreateApi = { base_version_id: null, operations: [{ op: 'unknown' }] };
// @ts-expect-error Known operation fields retain their declared types.
const invalidField: DatasetVersionCreateApi = { base_version_id: null, operations: [{ op: 'delete_rows', row_ids: [42] }] };
// @ts-expect-error Operation objects do not gain an open index signature.
const unknownField: DatasetVersionCreateApi = { base_version_id: null, operations: [{ op: 'update_cell', unknown: true }] };
`,
    ),
  ).toEqual([]);
  for (const anchor of [
    "parent_version_id",
    "base_version_id",
    "source_revision",
    "description_hint",
  ]) {
    expect(() =>
      repairs().repairDatasetSnapshotTypes(
        snapshotTypes.replace(anchor, "missing"),
      ),
    ).toThrow(/Contract post-processing failed/);
  }
});

const indexedTypes = `
type Credential = 'native' | 'external';
type TimestampSource = 'source_time' | 'entry_timestamp';
export type ModelHubOptimizeDatasetPromptTemplateExploreCreate200ResultsItem = {
  id?: string; input?: string; output?: string; right_answer?: string; [key: string]: number;
};
export type ModelHubOptimizeDatasetRightAnswersCreate200ResultsItem = {
  id?: string; input?: string; output?: string; right_answer?: string; [key: string]: number;
};
export type UsageLedgerV1EventsCreateBodyEventsItemAttributes = {
  credential_type?: Credential; request_id?: string; model?: string;
  task_disposition?: string; occurred_at_source?: TimestampSource; [key: string]: string;
};
export type Unrelated = { [key: string]: number };
`;

it("repairs thirteen index conflicts without losing named field types", () => {
  expect(diagnostics(indexedTypes)).toEqual(Array(13).fill(2411));
  const output = repairs().repairGeneratedIndexSignatures(indexedTypes);
  expect(
    output.match(/\[key: string\]: number \| string \| undefined/g),
  ).toHaveLength(2);
  expect(output).toContain(
    "export type Unrelated = { [key: string]: number };",
  );
  expect(
    diagnostics(
      output +
        `
const result: ModelHubOptimizeDatasetPromptTemplateExploreCreate200ResultsItem = { id: 'row', score: 42 };
const attributes: UsageLedgerV1EventsCreateBodyEventsItemAttributes = { request_id: 'request', extra: 'value' };
// @ts-expect-error Named fields keep their declared types.
const invalid: ModelHubOptimizeDatasetRightAnswersCreate200ResultsItem = { id: 42 };
// @ts-expect-error Reserved enums are not widened to arbitrary strings.
const invalidEnum: UsageLedgerV1EventsCreateBodyEventsItemAttributes = { credential_type: 'invalid' };
`,
    ),
  ).toEqual([]);
  expect(() =>
    repairs().repairGeneratedIndexSignatures(
      indexedTypes.replace("right_answer", "missing"),
    ),
  ).toThrow(/Contract post-processing failed/);
});

it("resolves hoisted operation enum constants without widening them", () => {
  const values = operationSchema.properties.op.enum;
  const enumType = values.map((value) => JSON.stringify(value)).join(" | ");
  const input =
    snapshotTypes.replace(enumType, "OperationKind") +
    `
const OperationKind = ${JSON.stringify(Object.fromEntries(values.map((value) => [value, value])))} as const;
type OperationKind = (typeof OperationKind)[keyof typeof OperationKind];
`;
  const output = repairs().repairDatasetSnapshotTypes(input);
  expect(output).toContain('"op": OperationKind');
  expect(diagnostics(output)).toEqual([]);
  expect(() =>
    repairs().repairDatasetSnapshotTypes(
      input.replace('"add_row":"add_row"', '"add_row":"unknown"'),
    ),
  ).toThrow(/Contract post-processing failed/);
});

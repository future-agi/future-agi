import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import ts from "typescript";

import { withNullableFields } from "./generate-openapi-client.mjs";
import {
  deduplicateTypeAliases,
  makeObjectPropertiesNullable,
  preserveDefaultLiterals,
} from "./openapi-typescript.mjs";

function diagnostics(source) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "openapi-types-test-"));
  try {
    const file = path.join(dir, "fixture.ts");
    fs.writeFileSync(file, source);
    const program = ts.createProgram([file], {
      strict: true,
      noEmit: true,
      types: [],
      skipLibCheck: true,
    });
    return ts.getPreEmitDiagnostics(program).map((error) => error.code);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

test("shares identical aliases without changing other declarations", () => {
  const source = `export type Params = { limit?: number };
export type Response = { results: string[] };
/** Another route shares the schema. */
export type Params = { limit?: number };
export const route = 'second';`;
  const result = deduplicateTypeAliases(source);
  assert.equal(result.match(/export type Params/g).length, 1);
  assert.ok(result.includes("export type Response"));
  assert.ok(result.includes("export const route"));
  assert.deepEqual(diagnostics(result), []);
});

test("fails on conflicting duplicates, including generic parameters", () => {
  for (const source of [
    "export type Params = { id: string }; export type Params = { id: number };",
    "export type Params<T> = T; export type Params<T extends string> = T;",
  ]) {
    assert.throws(
      () => deduplicateTypeAliases(source),
      /Conflicting generated type alias: Params/,
    );
  }
});

test("rejects invalid syntax rather than repairing partial output", () => {
  assert.throws(
    () => deduplicateTypeAliases("export type Params = {"),
    /invalid generated TypeScript/,
  );
});

test("preserves nested enum defaults without readonly arrays or assertions on schemas", () => {
  const source = `export const runtimeDefault = {
    isolation: 'dedicated_vm', nested: { policy: 'live' },
    domains: ['infrastructure', 'connectivity'], attempts: 2,
  };
  const value: { isolation: 'dedicated_vm'; nested: { policy: 'live' };
    domains: ('infrastructure' | 'connectivity')[]; attempts: number } = runtimeDefault;
  value.domains.push('infrastructure');`;
  assert.ok(diagnostics(source).includes(2322));
  const result = preserveDefaultLiterals(source);
  assert.deepEqual(diagnostics(result), []);
  assert.equal(preserveDefaultLiterals(result), result);
});

test("leaves invalid defaults visible to the compiler", () => {
  const source = `export const invalidDefault = { mode: 'invalid' };
    const value: { mode: 'valid' } = invalidDefault;`;
  assert.ok(diagnostics(preserveDefaultLiterals(source)).includes(2322));
  assert.equal(
    preserveDefaultLiterals("export const arrayDefault = [];"),
    "export const arrayDefault = [];",
  );
});

test("does not narrow unrelated constants or object keys", () => {
  const source = `export const ordinary = { 'mode': 'live' };
export const scalarDefault = 'live';`;
  assert.equal(preserveDefaultLiterals(source), source);
});

test("nullability is scoped to named fields of the selected object", () => {
  const source = `export const Body = zod.object({
    temperature: zod.number(),
    config: zod.object({ temperature: zod.number().optional(), model: zod.string() }).default(configDefault)
  });
  export const Other = zod.object({ config: zod.object({ temperature: zod.number() }) });`;
  const result = makeObjectPropertiesNullable(source, ["Body"], "config", [
    "temperature",
  ]);
  assert.equal(
    result,
    source.replace(
      "zod.number().optional()",
      "zod.number().optional().nullable()",
    ),
  );
  assert.throws(
    () => makeObjectPropertiesNullable(source, ["Missing"], "config", []),
    /Missing generated exports/,
  );
  assert.throws(
    () => makeObjectPropertiesNullable(source, ["Body"], "missing", []),
    /Missing generated property/,
  );
  assert.throws(
    () => makeObjectPropertiesNullable(source, ["Body"], "config", ["missing"]),
    /Missing generated property/,
  );
});

test("a nullable field's null union keeps its readOnly and writeOnly", () => {
  const person = { $ref: "#/components/schemas/HarnessVersionPerson" };
  const ready = { $ref: "#/components/schemas/HarnessReadyRelease" };
  const nullType = { type: "null" };
  // HarnessLockedVersion names locked_by, unlocked_by and ready_release as nullable refs.
  const schema = {
    type: "object",
    "x-nullable": true,
    properties: {
      id: { type: "string", format: "uuid", readOnly: true },
      environment_label: { type: "string", minLength: 1, "x-nullable": true },
      unlocked_at: {
        type: "string",
        format: "date-time",
        readOnly: true,
        "x-nullable": true,
      },
      note: { type: "string", writeOnly: true, "x-nullable": true },
      tags: {
        type: "array",
        items: { type: "string" },
        readOnly: true,
        "x-nullable": true,
      },
      details: {
        type: "object",
        properties: { reason: { type: "string" } },
        readOnly: true,
        "x-nullable": true,
      },
      locked_by: { ...person, readOnly: true },
      unlocked_by: person,
      ready_release: ready,
    },
  };
  const before = structuredClone(schema);
  const result = withNullableFields("HarnessLockedVersion", schema);
  assert.deepEqual(result, {
    type: "object",
    properties: {
      id: { type: "string", format: "uuid", readOnly: true },
      environment_label: {
        anyOf: [{ type: "string", minLength: 1 }, nullType],
      },
      unlocked_at: {
        readOnly: true,
        anyOf: [{ type: "string", format: "date-time" }, nullType],
      },
      note: { writeOnly: true, anyOf: [{ type: "string" }, nullType] },
      // An array or inline object keeps readOnly on the branch as well, so its
      // elements or properties stay readonly.
      tags: {
        readOnly: true,
        anyOf: [
          { type: "array", items: { type: "string" }, readOnly: true },
          nullType,
        ],
      },
      details: {
        readOnly: true,
        anyOf: [
          {
            type: "object",
            properties: { reason: { type: "string" } },
            readOnly: true,
          },
          nullType,
        ],
      },
      locked_by: { readOnly: true, anyOf: [person, nullType] },
      unlocked_by: { anyOf: [person, nullType] },
      ready_release: { anyOf: [ready, nullType] },
    },
  });
  for (const field of ["environment_label", "unlocked_by"]) {
    assert.equal(Object.hasOwn(result.properties[field], "readOnly"), false);
    assert.equal(Object.hasOwn(result.properties[field], "writeOnly"), false);
  }
  assert.deepEqual(schema, before);

  // A definition the nullable lists do not handle is returned as it was.
  const unlisted = {
    type: "object",
    properties: {
      created_by: { type: "string", readOnly: true, "x-nullable": true },
    },
  };
  assert.equal(withNullableFields("UnlistedDefinition", unlisted), unlisted);
});

// Shaped like the published PromptFolder definition after the OpenAPI 3 upgrade.
function promptFolderSchema() {
  return {
    required: ["name"],
    type: "object",
    properties: {
      id: { title: "Id", type: "string", format: "uuid", readOnly: true },
      name: { title: "Name", type: "string", maxLength: 255, minLength: 1 },
      organization: {
        title: "Organization",
        type: "string",
        format: "uuid",
        readOnly: true,
        "x-nullable": true,
      },
      workspace: {
        title: "Workspace",
        type: "string",
        format: "uuid",
        readOnly: true,
        "x-nullable": true,
      },
      created_at: {
        title: "Created at",
        type: "string",
        format: "date-time",
        readOnly: true,
      },
      updated_at: {
        title: "Updated at",
        type: "string",
        format: "date-time",
        readOnly: true,
      },
      is_sample: { title: "Is sample", type: "boolean", readOnly: true },
      parent_folder: {
        title: "Parent folder",
        type: "string",
        format: "uuid",
        "x-nullable": true,
      },
      created_by: {
        title: "Created by",
        description: "Return the name of the user who created this folder.",
        type: "string",
        readOnly: true,
        minLength: 1,
        "x-nullable": true,
      },
    },
  };
}

test("a global sample prompt folder's owner fields accept null", () => {
  const nullType = { type: "null" };
  const schema = promptFolderSchema();
  const before = structuredClone(schema);
  const result = withNullableFields("PromptFolder", schema);
  assert.deepEqual(result, {
    required: ["name"],
    type: "object",
    properties: {
      id: { title: "Id", type: "string", format: "uuid", readOnly: true },
      name: { title: "Name", type: "string", maxLength: 255, minLength: 1 },
      organization: {
        readOnly: true,
        anyOf: [
          { title: "Organization", type: "string", format: "uuid" },
          nullType,
        ],
      },
      workspace: {
        readOnly: true,
        anyOf: [
          { title: "Workspace", type: "string", format: "uuid" },
          nullType,
        ],
      },
      created_at: {
        title: "Created at",
        type: "string",
        format: "date-time",
        readOnly: true,
      },
      updated_at: {
        title: "Updated at",
        type: "string",
        format: "date-time",
        readOnly: true,
      },
      is_sample: { title: "Is sample", type: "boolean", readOnly: true },
      parent_folder: {
        anyOf: [
          { title: "Parent folder", type: "string", format: "uuid" },
          nullType,
        ],
      },
      created_by: {
        readOnly: true,
        anyOf: [
          {
            title: "Created by",
            description: "Return the name of the user who created this folder.",
            type: "string",
            minLength: 1,
          },
          nullType,
        ],
      },
    },
  });
  assert.deepEqual(schema, before);
});

// The create and update operations send the same PromptFolder definition as their
// body, and Orval leaves out of a body the fields whose own schema is readOnly. The
// bodies stay name and parent_folder if, after the null union, exactly the fields
// that were read-only before still read readOnly at the top level. Orval's omission
// itself shows only in the generated client.
test("prompt folder owner fields keep readOnly after the null union", () => {
  const schema = promptFolderSchema();
  const result = withNullableFields("PromptFolder", schema);
  const readOnlyFields = (properties) =>
    Object.entries(properties)
      .filter(([, property]) => property.readOnly === true)
      .map(([key]) => key);
  assert.deepEqual(readOnlyFields(result.properties), [
    "id",
    "organization",
    "workspace",
    "created_at",
    "updated_at",
    "is_sample",
    "created_by",
  ]);
  assert.deepEqual(
    readOnlyFields(result.properties),
    readOnlyFields(schema.properties),
  );
  // Writable fields stay writable, and parent_folder may be sent as null.
  for (const field of ["name", "parent_folder"]) {
    assert.equal(Object.hasOwn(result.properties[field], "readOnly"), false);
    assert.equal(Object.hasOwn(result.properties[field], "writeOnly"), false);
  }
  assert.ok(
    result.properties.parent_folder.anyOf.some((one) => one.type === "null"),
  );
  // A scalar branch moves readOnly to the wrapper, where Orval reads it.
  for (const field of ["organization", "workspace", "created_by"]) {
    for (const branch of result.properties[field].anyOf) {
      assert.equal(Object.hasOwn(branch, "readOnly"), false);
    }
  }
});

test("a comparison's grid, sides and grid cells can be null", () => {
  const ref = (name) => ({ $ref: `#/components/schemas/${name}` });
  const nullType = { type: "null" };
  const result = withNullableFields("WhyCompareResult", {
    type: "object",
    properties: {
      effect: { type: "number", "x-nullable": true },
      days: { type: "integer", minimum: 0 },
      interaction_grid: ref("WhyInteractionGrid"),
      sides: ref("WhySides"),
      with: ref("WhyCompareSide"),
    },
  });
  assert.deepEqual(result.properties.interaction_grid, {
    anyOf: [ref("WhyInteractionGrid"), nullType],
  });
  assert.deepEqual(result.properties.sides, {
    anyOf: [ref("WhySides"), nullType],
  });
  assert.deepEqual(result.properties.effect, {
    anyOf: [{ type: "number" }, nullType],
  });
  // Each group's side is always sent.
  assert.deepEqual(result.properties.with, ref("WhyCompareSide"));
  assert.deepEqual(result.properties.days, { type: "integer", minimum: 0 });

  const column = withNullableFields("WhyGridColumn", {
    type: "object",
    properties: {
      level: { type: "string", minLength: 1 },
      without: ref("WhyGridCell"),
      with: ref("WhyGridCell"),
    },
  });
  for (const side of ["with", "without"]) {
    assert.deepEqual(column.properties[side], {
      anyOf: [ref("WhyGridCell"), nullType],
    });
  }
  assert.deepEqual(column.properties.level, { type: "string", minLength: 1 });
});

import Ajv from "ajv";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { convert, check, swaggerPath } from "./generate.mjs";

// openapi.json is generated, not committed. Convert the checked-in Swagger
// once and share the result between the full-contract tests.
let full;
const fullContract = () =>
  (full ??= convert(readFileSync(swaggerPath, "utf8")));

const fixture = {
  swagger: "2.0",
  info: { title: "Test", version: "1" },
  securityDefinitions: { Key: { type: "apiKey", in: "header", name: "Key" } },
  security: [{ Key: [] }],
  produces: ["application/json"],
  definitions: {
    Item: {
      type: "object",
      required: ["id"],
      properties: {
        id: { type: "string", format: "uuid" },
        note: { type: "string", "x-nullable": true, default: null },
        tags: { type: "array", items: { type: "string", enum: ["a", "b"] } },
        value: { "x-oneOf": [{ type: "integer" }, { type: "string" }] },
        price: { type: "number", format: "decimal", default: 0 },
        data: {
          type: "object",
          additionalProperties: { type: "string", format: "date" },
        },
      },
    },
  },
  paths: {
    "/items/{id}": {
      parameters: [{ name: "id", in: "path", type: "string", required: true }],
      post: {
        operationId: "upload",
        security: [],
        consumes: ["multipart/form-data"],
        parameters: [
          { name: "file", in: "formData", type: "file", required: true },
          {
            name: "filter",
            in: "query",
            type: "array",
            items: { type: "integer" },
            collectionFormat: "multi",
          },
          { name: "token", in: "header", type: "string", required: true },
        ],
        responses: {
          201: {
            description: "created",
            schema: { $ref: "#/definitions/Item" },
          },
        },
      },
      put: {
        operationId: "replace",
        consumes: ["application/json"],
        parameters: [
          {
            name: "item",
            in: "body",
            required: true,
            schema: { $ref: "#/definitions/Item" },
          },
        ],
        responses: { 204: { description: "ok" } },
      },
    },
  },
};
test("body, multipart, repeated query, headers, auth and schema constraints", async () => {
  const d = JSON.parse(await convert(JSON.stringify(fixture)));
  const { post, put, parameters } = d.paths["/items/{id}"];
  assert.equal(parameters[0].in, "path");
  assert.deepEqual(d.security, fixture.security);
  assert.deepEqual(
    d.components.securitySchemes.Key,
    fixture.securityDefinitions.Key,
  );
  assert.deepEqual(post.security, []);
  assert.equal(post.parameters[0].explode, true);
  assert.equal(post.parameters[1].required, true);
  const form = post.requestBody.content["multipart/form-data"].schema;
  assert.deepEqual(form.required, ["file"]);
  assert.equal(form.properties.file.format, "binary");
  assert.equal(
    put.requestBody.content["application/json"].schema.$ref,
    "#/components/schemas/Item",
  );
  assert.equal(
    post.responses[201].content["application/json"].schema.$ref,
    "#/components/schemas/Item",
  );
  const { required, properties: p } = d.components.schemas.Item;
  assert.deepEqual(required, ["id"]);
  assert.equal(p.note.nullable, true);
  assert.equal(p.note.default, null);
  assert.deepEqual(p.tags.items.enum, ["a", "b"]);
  assert.equal(p.value.oneOf.length, 2);
  assert.equal(p.price.default, 0);
  assert.equal(p.price.format, "decimal");
  assert.equal(p.data.additionalProperties.format, "date");
});
test("invalid input, dangling and remote references fail closed", async () => {
  await assert.rejects(convert("{}"), /Swagger/);
  for (const ref of ["#/definitions/Missing", "https://example.org/x"]) {
    const bad = structuredClone(fixture);
    bad.paths["/items/{id}"].post.responses[201].schema.$ref = ref;
    await assert.rejects(convert(JSON.stringify(bad)), /ref|Missing/i);
  }
});
test("full checked-in contract keeps every operation and response and is byte stable", async () => {
  const text = readFileSync(swaggerPath, "utf8");
  const src = JSON.parse(text);
  const bytes = await fullContract();
  check(bytes, await convert(text));
  assert.throws(() => check(bytes, bytes + " "), /byte stable/);
  const d = JSON.parse(bytes);
  assert.match(d.openapi, /^3\.0\.\d+$/);
  assert.deepEqual(Object.keys(d.paths), Object.keys(src.paths));
  assert.deepEqual(d.security, src.security);
  for (const key of Object.keys(src.definitions))
    assert.ok(d.components.schemas[key], key);
  assert.deepEqual(
    d.components.schemas.PromptConfig.default,
    src.definitions.PromptConfig.default,
  );
  const upload =
    d.components.schemas.AttachmentImportRequest.oneOf[0].properties.upload;
  assert.equal(upload.allOf.length, 9);
  assert.deepEqual(upload.allOf.at(-1).anyOf, [
    { not: { required: ["segment_index"] } },
    { required: ["recording_id"] },
  ]);
  const resolve = (x) =>
    x?.$ref
      ? x.$ref
          .slice(2)
          .split("/")
          .reduce((v, k) => v[k], d)
      : x;
  const ids = new Set();
  for (const [path, item] of Object.entries(src.paths)) {
    const target = d.paths[path];
    const methods = (x) =>
      Object.keys(x)
        .filter((k) => k !== "parameters")
        .sort();
    assert.deepEqual(methods(target), methods(item), path);
    for (const method of methods(item)) {
      const a = item[method],
        b = target[method];
      assert.equal(b["x-original-operationId"] ?? b.operationId, a.operationId);
      assert.ok(!ids.has(b.operationId), b.operationId);
      ids.add(b.operationId);
      assert.deepEqual(Object.keys(b.responses), Object.keys(a.responses));
      assert.deepEqual(b.security, a.security);
      for (const r of b.security ?? d.security ?? [])
        for (const name of Object.keys(r))
          assert.ok(d.components.securitySchemes[name]);
      for (const param of [
        ...(item.parameters ?? []),
        ...(a.parameters ?? []),
      ]) {
        const body = resolve(b.requestBody);
        if (param.in === "body" || param.in === "formData") {
          assert.ok(body, path);
          if (param.in === "formData") {
            const forms = Object.values(body.content).map((v) =>
              resolve(v.schema),
            );
            assert.ok(
              forms.some((s) => s.properties?.[param.name]),
              path + " " + param.name,
            );
          }
        } else {
          const q = [...(target.parameters ?? []), ...(b.parameters ?? [])]
            .map(resolve)
            .find((q) => q.in === param.in && q.name === param.name);
          assert.ok(q, path + " " + param.name);
          assert.equal(!!q.required, !!param.required);
        }
      }
    }
  }
  console.log(
    d.openapi,
    Object.keys(d.paths).length,
    "paths",
    ids.size,
    "operations",
    Buffer.byteLength(bytes),
    "bytes",
  );
});

test("form fields, vendor unions, nullable enums and composite references", async () => {
  const src = structuredClone(fixture);
  const op = src.paths["/items/{id}"].post;
  op.consumes = ["application/x-www-form-urlencoded"];
  op.parameters = [
    { in: "formData", name: "title", type: "string", required: true },
  ];
  src.definitions.Special = {
    type: "object",
    properties: {
      result: {
        type: "object",
        "x-string-or-object": true,
        properties: { id: { type: "integer" } },
      },
      payload: { type: "object", "x-json-value": true },
      status: { type: "string", enum: ["open"], "x-nullable": true },
      item: { allOf: [{ $ref: "#/definitions/Item" }] },
      choice: { "x-anyOf": [{ type: "string" }, { type: "number" }] },
    },
  };
  const d = JSON.parse(await convert(JSON.stringify(src)));
  const body = d.paths["/items/{id}"].post.requestBody;
  assert.deepEqual(
    body.content["application/x-www-form-urlencoded"].schema.required,
    ["title"],
  );
  const p = d.components.schemas.Special.properties;
  assert.equal(p.result.oneOf[1].properties.id.type, "integer");
  assert.equal(p.payload.oneOf.length, 5);
  assert.deepEqual(p.status.enum, ["open", null]);
  assert.equal(p.item.allOf[0].$ref, "#/components/schemas/Item");
  assert.equal(p.choice.anyOf.length, 2);
});

test("int64 bounds survive JSON conversion without rounding", async () => {
  const text = JSON.stringify(fixture).replace(
    '"default":0',
    '"minimum":-9223372036854775808,"maximum":9223372036854775807',
  );
  const bytes = await convert(text);
  assert.ok(bytes.includes('"minimum":-9223372036854775808'));
  assert.ok(bytes.includes('"maximum":9223372036854775807'));
  await assert.rejects(
    convert(text.replace("-9223372036854775808", "9223372036854775806")),
    /Ambiguous integer/,
  );
});

test("nullable references keep the shared models and non-null constraints intact", async () => {
  const { components } = JSON.parse(await fullContract());
  const models = components.schemas;
  const ajv = new Ajv({ strict: false, validateFormats: false });
  const validate = (schema) => ajv.compile({ components, ...schema });
  const id = "00000000-0000-4000-8000-000000000001";
  const refusal = { code: "blocked", message: "Check failed" };
  for (const [parent, key, model, valid] of [
    [
      "SkillsContextDetail",
      "own_draft",
      "SkillsContextOwnDraft",
      { revision: 1, base_version: null },
    ],
    [
      "LatestLoadResult",
      "load",
      "LatestLoad",
      {
        version: 1,
        agent: {
          key: ["a"],
          name: "agent",
          service: "svc",
          project_id: id,
          project_name: "demo",
          name_source: "agent",
        },
        project: { id, name: "demo" },
        received_at: "2026-01-01T00:00:00Z",
      },
    ],
    [
      "LatestLoadResult",
      "fetch",
      "LatestFetch",
      {
        sdk_version: null,
        tracing_mode: null,
        can_record: true,
        client: "sdk",
      },
    ],
    [
      "AskQuestionSummary",
      "configured_eval",
      "AskConfiguredEvalSummary",
      {
        name: "test",
        eval_config_id: null,
        mapping: {},
        applied_settings: null,
      },
    ],
    ["AskCheckResponse", "refusal", "AskRefusal", refusal],
    ["AskEvaluationsResponse", "unavailable", "AskRefusal", refusal],
    [
      "ManagedCreditSummary",
      "gateway",
      "GatewayCreditState",
      { spent_usd: 1, held_usd: 2, available_usd: 3 },
    ],
  ]) {
    const property = models[parent].properties[key];
    const union = property.$ref
      ? models[property.$ref.split("/").at(-1)]
      : property;
    assert.ok(
      union.anyOf.some((branch) =>
        branch.allOf?.some(
          (part) => part.$ref === "#/components/schemas/" + model,
        ),
      ),
      key,
    );
    const field = validate(property);
    const shared = validate(models[model]);
    assert.equal(field(null), true, key);
    assert.equal(shared(null), false, model);
    assert.equal(field(valid), true, JSON.stringify(field.errors));
    assert.equal(shared(valid), true, model);
    for (const bad of [
      {},
      [],
      false,
      { ...valid, [Object.keys(valid)[0]]: [] },
    ])
      assert.equal(field(bad), false, key);
  }
});

test("nullable unions accept null and exactly the intended non-null alternatives", async () => {
  const { components } = JSON.parse(await fullContract());
  const ajv = new Ajv({ strict: false, validateFormats: false });
  function checkNullableTypes(node) {
    if (!node || typeof node !== "object") return;
    if (node.nullable === true)
      assert.equal(typeof node.type, "string", JSON.stringify(node));
    for (const child of Object.values(node)) checkNullableTypes(child);
  }
  checkNullableTypes(components);
  for (const [parent, key, good, bad] of [
    [
      "EvalTemplateDetailResponseResult",
      "choices",
      [[1], { a: 2 }],
      ["a", false],
    ],
    ...["SkillsError", "SkillsHubV11Error"].map((parent) => [
      parent,
      "detail",
      ["oops", { revision: 1 }],
      [42, [], { revision: "bad" }],
    ]),
    [
      "AccountsErrorResponse",
      "result",
      ["oops", { message: "test" }],
      [false, []],
    ],
    [
      "GatewayPlaygroundTestRequest",
      "tool_choice",
      [true, 1, [], "auto", { a: 1 }],
      [],
    ],
    [
      "HostUpdateStatusResponseResultSnapshotAutomation",
      "maintenance_window",
      [{ kind: "always", timezone: "UTC" }],
      [{}, false],
    ],
    ["HostUpdateStatusResponseResultSnapshot", "last_run", [], [{}, false]],
  ]) {
    const check = ajv.compile({
      components,
      ...components.schemas[parent].properties[key],
    });
    for (const value of [null, ...good])
      assert.equal(
        check(value),
        true,
        parent + " " + JSON.stringify(check.errors),
      );
    for (const value of bad) assert.equal(check(value), false, parent);
  }
});

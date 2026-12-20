import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { convert, check, swaggerPath, outputPath } from "./generate.mjs";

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
  const bytes = await convert(text);
  check(bytes, await convert(text));
  check(bytes, readFileSync(outputPath, "utf8"));
  assert.throws(() => check(bytes, bytes + " "), /stale/);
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

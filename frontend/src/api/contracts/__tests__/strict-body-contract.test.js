/* eslint-env node */
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { OPENAPI_CONTRACT } from "../openapi-contract.generated";
import { STRICT_ROUTES } from "../strictRoutes.generated";
import { STRICT_BODY_CONTRACT } from "../strict-body.generated";

const BODY_SCHEMA_KEYS = [
  "$ref",
  "additionalProperties",
  "items",
  "properties",
  "type",
];

const compactSchema = (schema) => {
  if (!schema || typeof schema !== "object") return schema;
  if (Array.isArray(schema)) return schema.map(compactSchema);

  const compact = {};
  for (const key of BODY_SCHEMA_KEYS) {
    if (!Object.hasOwn(schema, key)) continue;
    if (key === "properties") {
      compact.properties = Object.fromEntries(
        Object.entries(schema.properties || {}).map(([name, value]) => [
          name,
          compactSchema(value),
        ]),
      );
    } else if (key === "items" || key === "additionalProperties") {
      compact[key] = compactSchema(schema[key]);
    } else {
      compact[key] = schema[key];
    }
  }
  return compact;
};

const collectRefs = (value, names) => {
  if (!value || typeof value !== "object") return;
  if (Array.isArray(value)) {
    value.forEach((item) => collectRefs(item, names));
    return;
  }
  if (typeof value.$ref === "string") {
    const match = value.$ref.match(/^#\/definitions\/(.+)$/);
    if (match) names.add(match[1]);
  }
  Object.values(value).forEach((child) => collectRefs(child, names));
};

const bodyDefinitionNames = () => {
  const names = new Set();
  Object.values(OPENAPI_CONTRACT.endpoints).forEach((methods) =>
    Object.values(methods).forEach((operation) =>
      collectRefs(operation.requestBody, names),
    ),
  );

  const pending = [...names];
  const seen = new Set();
  while (pending.length) {
    const name = pending.pop();
    if (seen.has(name)) continue;
    seen.add(name);
    collectRefs(OPENAPI_CONTRACT.definitions[name], names);
    for (const next of names) {
      if (!seen.has(next) && !pending.includes(next)) pending.push(next);
    }
  }
  return names;
};

const existingStrictRoutes = () =>
  STRICT_ROUTES.filter(
    ([method, url]) => OPENAPI_CONTRACT.endpoints[url]?.[method],
  );

describe("strict request-body manifest", () => {
  it("does not statically import the full contract or generated Zod client", () => {
    const source = fs.readFileSync(
      path.resolve(process.cwd(), "src/api/contracts/strictBody.js"),
      "utf8",
    );

    expect(source).not.toMatch(
      /from\s+["'][^"']*openapi-contract(?:\.generated)?/,
    );
    expect(source).not.toMatch(/from\s+["'][^"']*api\.zod/);
  });

  it("keeps endpoint precedence and methods identical to the OpenAPI contract", () => {
    const expected = Object.entries(OPENAPI_CONTRACT.endpoints).map(
      ([url, methods]) => [url, Object.keys(methods).sort()],
    );

    expect(STRICT_BODY_CONTRACT.paths).toEqual(expected);
  });

  it("keeps every request-body schema and transitive field definition in parity", () => {
    const expectedBodies = {};
    Object.entries(OPENAPI_CONTRACT.endpoints).forEach(([url, methods]) => {
      Object.entries(methods).forEach(([method, operation]) => {
        if (operation.requestBody)
          (expectedBodies[url] ||= {})[method] = compactSchema(
            operation.requestBody,
          );
      });
    });

    expect(STRICT_BODY_CONTRACT.requestBodies).toEqual(expectedBodies);

    const expectedDefinitions = Object.fromEntries(
      [...bodyDefinitionNames()].map((name) => [
        name,
        compactSchema(OPENAPI_CONTRACT.definitions[name]),
      ]),
    );
    expect(STRICT_BODY_CONTRACT.definitions).toEqual(expectedDefinitions);
  });

  it("keeps strict route field definitions aligned", () => {
    for (const [method, url] of existingStrictRoutes()) {
      const operation = OPENAPI_CONTRACT.endpoints[url][method];
      const body = STRICT_BODY_CONTRACT.requestBodies[url][method];
      expect(body).toEqual(compactSchema(operation.requestBody));

      const definition = operation.requestBody?.$ref?.replace(
        "#/definitions/",
        "",
      );
      if (definition) {
        expect(
          Object.keys(
            STRICT_BODY_CONTRACT.definitions[definition]?.properties || {},
          ),
        ).toEqual(
          Object.keys(
            OPENAPI_CONTRACT.definitions[definition]?.properties || {},
          ),
        );
      }
    }
  });
});

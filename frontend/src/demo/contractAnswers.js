/* An empty answer for an endpoint without sample data, in the shape dev's API
   contract gives it: no rows, zeros and nulls. */
import { OPENAPI_CONTRACT } from "src/api/contracts/openapi-contract.generated";

const { endpoints, definitions } = OPENAPI_CONTRACT;
const FORMATS = {
  "date-time": "2026-12-01T09:00:00Z",
  uuid: "00000000-0000-4000-a000-000000000000",
};

const blank = (schema, key = "", seen = []) => {
  if (schema.$ref) {
    const name = schema.$ref.split("/").pop();
    return seen.includes(name)
      ? null
      : blank(definitions[name] ?? {}, key, [...seen, name]);
  }
  if (schema["x-nullable"]) return null;
  if (schema.allOf) return blank(schema.allOf[0], key, seen);
  if (schema.enum) return schema.enum[0];
  if (schema.type === "array") return [];
  if (schema.properties) {
    const wanted = new Set([...(schema.required ?? []), "result", "results"]);
    return Object.fromEntries(
      Object.entries(schema.properties)
        .filter(([name]) => wanted.has(name))
        .map(([name, one]) => [name, blank(one, name, seen)]),
    );
  }
  if (schema.type === "integer" || schema.type === "number") {
    return ["total_pages", "current_page", "page"].includes(key) ? 1 : 0;
  }
  if (schema.type === "boolean") return key === "status";
  if (schema.type === "string") return FORMATS[schema.format] ?? "";
  return {};
};

const pattern = (path) =>
  new RegExp(
    `^${path
      .replace(/[.*+?^$()|[\]\\]/g, "\\$&")
      .replace(/\{\w+\}/g, "[^/]+")
      .replace(/\/$/, "/?")}$`,
  );
// Fixed paths before those with an id in the same place.
const paths = Object.keys(endpoints)
  .sort((a, b) => a.split("{").length - b.split("{").length)
  .map((path) => ({ path, re: pattern(path) }));

/** @returns the empty answer, or undefined when the contract has none */
export const contractAnswer = (method, path) => {
  const found = paths.find(
    (one) => one.re.test(path) && endpoints[one.path][method],
  );
  if (!found) return undefined;
  const { responses } = endpoints[found.path][method];
  const ok = Object.keys(responses).find((status) => status.startsWith("2"));
  return ok ? blank(responses[ok]) : undefined;
};

import { describe, expect, it } from "vitest";

import { findOpenApiEndpoint } from "src/api/contracts/openapi-contract";
import { OPENAPI_CONTRACT } from "src/api/contracts/openapi-contract.generated";
import { findReadQueryPostTemplate } from "src/api/contracts/read-query-routes";
import { READ_QUERY_ROUTES } from "src/api/contracts/read-query-routes.generated";

type Operation = { readQueryPost?: boolean };
const endpoints = OPENAPI_CONTRACT.endpoints as unknown as Record<
  string,
  Record<string, Operation>
>;
const templates = Object.keys(endpoints);
const PARAM_RE = /\{[^}]+\}/g;

// What readQuery() decided when it used the full contract.
const contractTemplate = (url: string): string | null => {
  const endpoint = findOpenApiEndpoint(url, "post");
  return endpoint?.contract.readQueryPost ? endpoint.template : null;
};

// Fixed segments by slash count and position. A URL that puts one template's
// fixed segment where another template has a parameter is where the more
// specific template must win: probe other paths with the routed templates'
// segments, and the routed templates with every contract segment.
function segmentsByPosition(source: string[]): Map<string, Set<string>> {
  const byPosition = new Map<string, Set<string>>();
  for (const template of source) {
    const segments = template.split("/");
    segments.forEach((segment, position) => {
      if (!segment || segment.includes("{")) return;
      const key = `${segments.length}:${position}`;
      if (!byPosition.has(key)) byPosition.set(key, new Set());
      byPosition.get(key)?.add(segment);
    });
  }
  return byPosition;
}
const routedTemplates = new Set(
  READ_QUERY_ROUTES.map(([template]) => template),
);
const routeSegments = segmentsByPosition([...routedTemplates]);
const contractSegments = segmentsByPosition(templates);

function sampleUrls(template: string): string[] {
  const segments = template.split("/");
  const fill = (position: number, value: string) =>
    segments
      .map((segment, index) =>
        index === position ? value : segment.replace(PARAM_RE, "sample-id"),
      )
      .join("/");
  const urls = [fill(-1, "")];
  segments.forEach((segment, position) => {
    if (!segment.includes("{")) return;
    const probes = routedTemplates.has(template)
      ? contractSegments
      : routeSegments;
    for (const value of probes.get(`${segments.length}:${position}`) || []) {
      urls.push(fill(position, value));
    }
  });
  return urls.flatMap((url) => [
    url,
    `${url}?project_id=sample-id`,
    `https://api.example.test${url}`,
  ]);
}

describe("generated read query routes", () => {
  it("lists exactly the contract's POST reads", () => {
    const routed = READ_QUERY_ROUTES.filter(([, post]) => post)
      .map(([template]) => template)
      .sort();
    const declared = templates
      .filter((template) => endpoints[template].post?.readQueryPost)
      .sort();

    expect(declared.length).toBeGreaterThan(0);
    expect(routed).toEqual(declared);
  });

  it("stays a small subset of the contract", () => {
    expect(READ_QUERY_ROUTES.length).toBeLessThan(templates.length / 10);
    for (const [template] of READ_QUERY_ROUTES) {
      expect(templates).toContain(template);
    }
  });

  // readQuery() picks GET or POST from the URL alone, so one pass over every
  // contract path covers every operation on it.
  it("routes every contract path the same way as the full contract matcher", () => {
    const mismatches: string[] = [];
    let checked = 0;
    for (const template of templates) {
      for (const url of sampleUrls(template)) {
        checked += 1;
        const expected = contractTemplate(url);
        const actual = findReadQueryPostTemplate(url);
        if (actual !== expected) {
          mismatches.push(`${template} via ${url}: ${actual} != ${expected}`);
        }
      }
    }

    expect(mismatches).toEqual([]);
    expect(checked).toBeGreaterThanOrEqual(templates.length * 3);
  });

  it("sends declared reads as POST and keeps other reads on GET", () => {
    expect(findReadQueryPostTemplate("/tracer/users/?project_id=1")).toBe(
      "/tracer/users/",
    );
    expect(findReadQueryPostTemplate("/tracer/trace-session/abc/query/")).toBe(
      "/tracer/trace-session/{id}/query/",
    );
    expect(findReadQueryPostTemplate("/tracer/trace/")).toBeNull();
    expect(findReadQueryPostTemplate("/tracer/derived-metrics/")).toBeNull();
    expect(findReadQueryPostTemplate("/accounts/user-info/")).toBeNull();
    expect(findReadQueryPostTemplate("")).toBeNull();
  });
});

import { describe, expect, it } from "vitest";
import { createRouter, on, reply } from "../router";

const routes = [
  on("get /things/{id}/", ({ params, query }) => ({ ...params, ...query })),
  on("post /things/", ({ body }) => reply(201, body)),
];

describe("demo router", () => {
  it("reads the path, the query and the body", () => {
    const { answer } = createRouter(routes);
    expect(answer("GET", "/things/7/?a=1", { b: 2, c: null }).data).toEqual({
      id: "7",
      a: "1",
      b: 2,
    });
    expect(answer("post", "/things/", {}, '{"name":"x"}')).toEqual({
      status: 201,
      data: { name: "x" },
    });
  });

  it("drops the API host's own path", () => {
    const { answer } = createRouter(routes, { basePath: "/api" });
    expect(answer("get", "https://host.test/api/things/7/").data.id).toBe("7");
  });

  it("hands out copies, so a screen can't edit the sample data", () => {
    const thing = { list: [1] };
    const { answer } = createRouter([on("get /one/", () => thing)]);
    answer("get", "/one/").data.list.push(2);
    expect(thing.list).toEqual([1]);
  });

  it("uses the empty answers next, and records what has none", () => {
    const { answer, misses } = createRouter(routes, {
      empties: { "get /empty/": { count: 0 } },
    });
    expect(answer("get", "/empty/").data).toEqual({ count: 0 });
    expect(answer("get", "/nothing/").data.result).toEqual([]);
    expect([...misses]).toEqual(["get /nothing/"]);
  });
});

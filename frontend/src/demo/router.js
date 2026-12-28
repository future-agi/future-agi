/* Answers one API request from the sample data. No network, no DOM. */

export class DemoReply {
  constructor(status, data) {
    this.status = status;
    this.data = data;
  }
}
/** A handler returns this to answer with a status other than 200. */
export const reply = (status, data) => new DemoReply(status, data);

const toRegExp = (path) => {
  const names = [];
  const source = path
    .replace(/[.*+?^$()|[\]\\]/g, "\\$&")
    .replace(/\{(\w+)\}/g, (_, name) => {
      names.push(name);
      return "([^/]+)";
    })
    .replace(/\/$/, "/?");
  return { re: new RegExp(`^${source}$`), names };
};

/**
 * One route: `on("get /simulate/api/run-groups/{id}/", ({ params }) => …)`.
 * The handler gets `{ params, query, body, path, method }`.
 */
export const on = (spec, handler) => {
  const [method, path] = spec.split(" ");
  return { method, path, handler, ...toRegExp(path) };
};

const readBody = (data) => {
  if (typeof data !== "string") return data ?? {};
  try {
    return JSON.parse(data);
  } catch {
    return {};
  }
};

const readQuery = (searchParams, extra) => {
  const query = Object.fromEntries(searchParams);
  Object.entries(extra ?? {}).forEach(([key, value]) => {
    if (value !== undefined && value !== null) query[key] = value;
  });
  return query;
};

export const createRouter = (routes, { empties = {}, basePath = "" } = {}) => {
  const misses = new Set();
  const emptyRoutes = Object.entries(empties).map(([spec, data]) =>
    on(spec, () => data),
  );

  const find = (list, method, path) => {
    for (const route of list) {
      if (route.method !== method) continue;
      const match = route.re.exec(path);
      if (match) {
        return {
          route,
          params: Object.fromEntries(
            route.names.map((name, i) => [
              name,
              decodeURIComponent(match[i + 1]),
            ]),
          ),
        };
      }
    }
    return null;
  };

  const answer = (rawMethod, url, params, data) => {
    const method = (rawMethod || "get").toLowerCase();
    const u = new URL(url, "https://demo.invalid");
    const path =
      basePath && u.pathname.startsWith(`${basePath}/`)
        ? u.pathname.slice(basePath.length)
        : u.pathname;
    const hit =
      find(routes, method, path) || find(emptyRoutes, method, path) || null;
    if (!hit) {
      misses.add(`${method} ${path}`);
      return {
        status: 200,
        data: { status: true, result: method === "get" ? [] : {} },
        missing: { method, path },
      };
    }
    const result = hit.route.handler({
      method,
      path,
      params: hit.params,
      query: readQuery(u.searchParams, params),
      body: readBody(data),
    });
    const answered =
      result instanceof DemoReply
        ? { status: result.status, data: result.data }
        : { status: 200, data: result };
    // A copy, so a screen can never edit the sample data by reference.
    return {
      status: answered.status,
      data:
        answered.data === undefined || answered.data instanceof Blob
          ? answered.data
          : structuredClone(answered.data),
    };
  };

  return { answer, misses };
};

import { READ_QUERY_ROUTES } from "./read-query-routes.generated";

// Same matching rules as findOpenApiEndpoint() in openapi-contract.js, over
// the small generated route list instead of the full contract.
const PARAM_RE = /\{[^}]+\}/g;

const escapeRegExp = (value: string) =>
  value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

const pathGroup = (path: string) =>
  path.split("/").filter(Boolean)[0] || "root";

const routes = READ_QUERY_ROUTES.map(([template, readQueryPost]) => ({
  template,
  readQueryPost,
  group: pathGroup(template),
  regex: new RegExp(
    `^${template.split(PARAM_RE).map(escapeRegExp).join("[^/]+")}$`,
  ),
}));

function requestPath(url: string): string {
  if (!url) return "";
  try {
    return new URL(String(url), "http://futureagi.local").pathname;
  } catch {
    const [path] = String(url).split("?");
    return path.startsWith("/") ? path : `/${path}`;
  }
}

// Returns the contract path template when this read is sent as a POST body,
// or null when it stays a GET.
export function findReadQueryPostTemplate(url: string): string | null {
  const pathname = requestPath(url);
  const group = pathGroup(pathname);
  const route = routes.find(
    (entry) => entry.group === group && entry.regex.test(pathname),
  );
  return route?.readQueryPost ? route.template : null;
}

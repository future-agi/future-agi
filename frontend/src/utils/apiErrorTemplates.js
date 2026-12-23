import { API_SURFACE_PATHS } from "src/api/contracts/api-surface.generated.js";
import { analyticsRoutePath } from "src/utils/analyticsRouteSegments";

const PARAM = "{id}";
const UNMATCHED = "unmatched";

// The last parameter of this template takes the rest of the path, which can
// have several segments.
const REMAINDER_TEMPLATES = new Set([
  "/simulate/api/harness/ingress/{token}/{target_path}",
]);

const newNode = () => ({
  literals: new Map(),
  param: null,
  remainder: null,
  template: null,
});

function addTemplate(root, template) {
  const parts = template.split("/").filter(Boolean);
  const kinds = [];
  for (const part of parts) {
    if (/^\{[^{}/]+\}$/.test(part)) kinds.push("param");
    // A parameter inside a segment ("login{format}") is not supported; the
    // template is left out rather than turned into a wildcard.
    else if (/[{}]/.test(part)) return;
    else kinds.push("literal");
  }
  const shown = parts.map((part, i) => (kinds[i] === "param" ? PARAM : part));
  const trailingSlash = parts.length > 0 && template.endsWith("/");
  const output = `/${shown.join("/")}${trailingSlash ? "/" : ""}`;
  const remainder =
    REMAINDER_TEMPLATES.has(template) && kinds[kinds.length - 1] === "param";

  let node = root;
  for (let i = 0; i < parts.length; i += 1) {
    if (remainder && i === parts.length - 1) {
      node.remainder ??= output;
      return;
    }
    if (kinds[i] === "param") {
      node.param ??= newNode();
      node = node.param;
    } else {
      if (!node.literals.has(parts[i])) node.literals.set(parts[i], newNode());
      node = node.literals.get(parts[i]);
    }
  }
  node.template ??= output;
}

let catalogue;
const apiCatalogue = () => {
  if (!catalogue) {
    catalogue = newNode();
    Object.keys(API_SURFACE_PATHS).forEach((template) =>
      addTemplate(catalogue, template),
    );
  }
  return catalogue;
};

// Literals first, then a parameter at the same position; a literal that
// leads nowhere is retried as a parameter. Only catalogue text and {id} are
// ever returned, never a segment of the request.
function matchSegments(node, segments, index) {
  if (index === segments.length) return node.template;
  const literal = node.literals.get(segments[index]);
  const viaLiteral = literal && matchSegments(literal, segments, index + 1);
  if (viaLiteral) return viaLiteral;
  const viaParam =
    node.param && matchSegments(node.param, segments, index + 1);
  if (viaParam) return viaParam;
  return node.remainder;
}

// `path` is the request path below the API mount, still percent-encoded: an
// encoded "/" stays inside its segment.
export function apiRouteTemplate(path) {
  if (typeof path !== "string" || !path.startsWith("/") || path.includes("//"))
    return UNMATCHED;
  const segments = path.split("/").filter(Boolean);
  return matchSegments(apiCatalogue(), segments, 0) || UNMATCHED;
}

let pageRoutes;

// The router publishes the route tree it committed; the returned function
// withdraws it.
export function setApiErrorPageRoutes(routes) {
  pageRoutes = routes;
  return () => {
    if (pageRoutes === routes) pageRoutes = undefined;
  };
}

// Route definitions only: parameters, splats and the 404 catch-all become
// {id}, whatever the address contains.
export function apiErrorPageTemplate(routes, pathname) {
  if (!Array.isArray(routes) || !routes.length) return UNMATCHED;
  return analyticsRoutePath(routes, pathname)
    .split("/")
    .map((segment) => (segment === ":id" ? PARAM : segment))
    .join("/");
}

export const currentApiErrorPageTemplate = (pathname) =>
  apiErrorPageTemplate(pageRoutes, pathname);

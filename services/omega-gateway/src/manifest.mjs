// The route wall: what the Future AGI gateway admits, compiled from the Console route manifest
// that EE serves at runtime (manifest-source.mjs). This repository holds no copy of EE's route
// list; the tests use a synthetic fixture (test/fixtures/).
//
// The compiler mirrors EE's rule for rule: the same strict schema, the same parameter patterns
// and the same "a literal segment beats a parameter" tie-break. Nothing
// else decides admission: a method and path pair with no `routes` entry is refused (default
// deny), and no hand-written route regex lives outside this compiler.
//
// The gateway compiles `routes` only. `eeOnly` entries are validated so a typo cannot hide
// there, but they are never admitted: EE serves them to direct host clients, never to a browser.
//
// A route may carry `credential: "channel"` (its channel token is its only credential,
// channel-token/serve.mjs), `"channel-mint"` (a key route whose answer is such a token),
// `"trigger-signature"` (only on the routes the route policy names), or `"device-auth"`
// (only the 4 fixed CLI device-auth routes under `/workspace/auth/*`); absent means a host key.
// channel-token/manifest-credential.mjs holds the rules, the same as EE's.
//
// `hidden` names the features the Console does not show; EE's embedded Console reads the same
// list, so screens and routes are one switch. Each route under a hidden feature's paths keeps its
// classes and carries `hiddenBy`; server.mjs answers it 404 `not_found` in EE's own envelope, for
// every role, and never forwards it. Deleting the entry turns it back on.
import {
  checkChannelBindings,
  routeCredentialOf,
} from "./channel-token/manifest-credential.mjs";

export const CONSOLE_ROUTE_MANIFEST_SCHEMA = "console-route-manifest/v1";

/** The exact 4 unauthenticated/self-authenticated CLI device-auth routes permitted under W2. */
export const DEVICE_AUTH_ROUTE_IDS = Object.freeze(
  new Set([
    "POST /workspace/auth/device/start",
    "POST /workspace/auth/device/poll",
    "POST /workspace/auth/token/refresh",
    "POST /workspace/auth/logout",
  ]),
);

const DEVICE_AUTH_PUBLIC_ALIASES = Object.freeze({
  "/v1/auth/device/start": "/workspace/auth/device/start",
  "/v1/auth/device/poll": "/workspace/auth/device/poll",
  "/v1/auth/token/refresh": "/workspace/auth/token/refresh",
  "/v1/auth/logout": "/workspace/auth/logout",
});

/**
 * Maps ONLY the 4 exact public CLI device-auth paths (`POST /v1/auth/*`) to their
 * W2 `/workspace/auth/*` manifest counterparts; every other path returns `null`.
 */
export function resolveDeviceAuthAlias(method, path) {
  if (
    String(method || "").toUpperCase() === "POST" &&
    typeof path === "string" &&
    Object.hasOwn(DEVICE_AUTH_PUBLIC_ALIASES, path)
  ) {
    return DEVICE_AUTH_PUBLIC_ALIASES[path];
  }
  return null;
}

/** True only for the CLI device-auth logout manifest path (which may forward Authorization). */
export function isDeviceAuthLogoutPath(path) {
  return path === "/workspace/auth/logout";
}

/** True for browser-surface `/workspace/*` routes forwarded to EE. */
export function isWorkspaceRoutePath(path) {
  return typeof path === "string" && path.startsWith("/workspace/");
}

/** The methods a manifest route may name; nothing else is ever admitted. */
export const ROUTE_METHODS = Object.freeze([
  "GET",
  "POST",
  "PUT",
  "PATCH",
  "DELETE",
]);
export const ROLE_RANK = Object.freeze({ viewer: 0, member: 1, admin: 2, owner: 3 });
const PARAM = /^\{([a-zA-Z][a-zA-Z0-9]*)\}$/;
const LITERAL = /^[a-z0-9][a-z0-9-]*$/;
const NAME = /^[a-zA-Z][a-zA-Z0-9]*$/;
const FEATURE = /^[a-z][a-z0-9-]*$/;
const HIDDEN_PATH = /^\/workspace(?:\/[a-z0-9][a-z0-9-]*)+$/;

function object(value, name) {
  if (value === null || typeof value !== "object" || Array.isArray(value))
    throw new Error(`Route manifest ${name} must be an object.`);
  return value;
}

function exact(value, keys, name, optional = []) {
  if (
    !keys.every((key) => Object.hasOwn(value, key)) ||
    !Object.keys(value).every(
      (key) => keys.includes(key) || optional.includes(key),
    )
  ) {
    throw new Error(`Route manifest ${name} has missing or unknown fields.`);
  }
}

/** Strict like the routes: a typo in `hidden` fails the compile instead of hiding nothing or too much. */
function compileHidden(input) {
  const features = [];
  const seen = new Set();
  for (const [id, raw] of Object.entries(object(input, "hidden"))) {
    if (!FEATURE.test(id)) throw new Error(`Invalid hidden feature ${id}.`);
    const entry = object(raw, `hidden feature ${id}`);
    exact(entry, ["until", "paths"], `hidden feature ${id}`);
    if (typeof entry.until !== "string" || entry.until.trim() === "")
      throw new Error(`Hidden feature ${id} needs an until.`);
    if (!Array.isArray(entry.paths) || entry.paths.length === 0)
      throw new Error(`Hidden feature ${id} needs paths.`);
    for (const path of entry.paths) {
      if (typeof path !== "string" || !HIDDEN_PATH.test(path))
        throw new Error(
          `Hidden feature ${id} has an invalid path ${String(path)}.`,
        );
      if (seen.has(path))
        throw new Error(`Hidden path ${path} is listed twice.`);
      seen.add(path);
    }
    features.push(
      Object.freeze({
        id,
        until: entry.until,
        paths: Object.freeze([...entry.paths]),
      }),
    );
  }
  return features;
}

/** The hidden feature whose path is this route template or a prefix of it; two may not claim one route. */
function hiddenFeatureOf(features, path) {
  const owners = features.filter((feature) =>
    feature.paths.some(
      (prefix) => path === prefix || path.startsWith(`${prefix}/`),
    ),
  );
  if (owners.length > 1)
    throw new Error(`Route ${path} is hidden by two features.`);
  return owners[0]?.id;
}

/**
 * Strict: an unknown field, class, parameter or a duplicate route fails the
 * compile, so a typo can never widen the wall.
 *
 * @returns {{ routes: readonly object[], eeOnly: readonly object[], hidden: readonly object[], match(method: string, path: string): object | undefined }}
 */
export function compileConsoleRouteManifest(
  input,
  { triggerSignatureRoutes } = {},
) {
  const manifest = object(input, "manifest");
  exact(
    manifest,
    [
      "schemaVersion",
      "about",
      "params",
      "scopeParams",
      "classes",
      "hidden",
      "routes",
      "eeOnly",
    ],
    "manifest",
  );
  if (manifest.schemaVersion !== CONSOLE_ROUTE_MANIFEST_SCHEMA)
    throw new Error("Unsupported route manifest schema.");
  const params = new Map();
  for (const [name, pattern] of Object.entries(
    object(manifest.params, "params"),
  )) {
    if (!NAME.test(name) || typeof pattern !== "string")
      throw new Error(`Invalid route parameter ${name}.`);
    new RegExp(`^(?:${pattern})$`, "u");
    params.set(name, pattern);
  }
  const scopeParams = new Map();
  for (const [name, field] of Object.entries(
    object(manifest.scopeParams, "scopeParams"),
  )) {
    if (!params.has(name) || (field !== "orgId" && field !== "workspaceId"))
      throw new Error(`Invalid scope parameter ${name}.`);
    scopeParams.set(name, field);
  }
  const classes = object(manifest.classes, "classes");
  exact(classes, ["role", "body", "timeout", "rate"], "classes");
  const allowed = (name) => {
    if (!Array.isArray(classes[name]))
      throw new Error(`Route manifest class ${name} must be a list.`);
    return classes[name];
  };
  if (
    !Array.isArray(manifest.routes) ||
    manifest.routes.length === 0 ||
    !Array.isArray(manifest.eeOnly)
  ) {
    throw new Error("Route manifest needs routes and an eeOnly list.");
  }
  const hidden = compileHidden(manifest.hidden);
  const seen = new Set();
  const compiled = [];
  const eeOnly = [];
  const entries = [
    ...manifest.routes.map((raw) => ({ raw, surface: "browser" })),
    ...manifest.eeOnly.map((raw) => ({ raw, surface: "ee-only" })),
  ];
  for (const { raw, surface } of entries) {
    const route = object(raw, "route");
    exact(
      route,
      ["method", "path", "role", "body", "timeout", "rate"],
      "route",
      ["credential", "emergency", "budgets", "humanOnly"],
    );
    if (
      route.humanOnly !== undefined &&
      typeof route.humanOnly !== "boolean"
    ) {
      throw new Error(
        `Route ${String(route.path)} has a non-boolean humanOnly flag.`,
      );
    }
    if (
      route.emergency !== undefined &&
      !["workspace", "organization"].includes(route.emergency)
    )
      throw new Error("Unknown emergency authority class.");
    if (!ROUTE_METHODS.includes(route.method))
      throw new Error(
        `Route manifest method ${String(route.method)} is not supported.`,
      );
    for (const name of ["role", "body", "timeout", "rate"]) {
      if (
        !allowed(name).includes(route[name]) ||
        (name === "role" && !Object.hasOwn(ROLE_RANK, route[name]))
      ) {
        throw new Error(
          `Route ${String(route.path)} has an unknown ${name} class.`,
        );
      }
    }
    const path = route.path;
    // Browser routes are /workspace only; eeOnly never is.
    if (
      typeof path !== "string" ||
      !path.startsWith("/") ||
      (surface === "browser") !== /^\/workspace(?:\/|$)/.test(path)
    ) {
      throw new Error(`Route ${String(path)} is in the wrong manifest list.`);
    }
    const id = `${route.method} ${path}`;
    if (seen.has(id)) throw new Error(`Duplicate manifest route ${id}.`);
    seen.add(id);
    const scoped = [];
    const source = path
      .split("/")
      .slice(1)
      .map((segment) => {
        const param = PARAM.exec(segment)?.[1];
        if (param !== undefined) {
          const pattern = params.get(param);
          if (pattern === undefined)
            throw new Error(
              `Route ${id} uses an undeclared parameter ${param}.`,
            );
          const field = scopeParams.get(param);
          if (field === undefined) return `(?:${pattern})`;
          if (scoped.some(([name]) => name === param))
            throw new Error(
              `Route ${id} repeats the scope parameter ${param}.`,
            );
          scoped.push([param, field]);
          return `(?<${param}>${pattern})`;
        }
        if (!LITERAL.test(segment))
          throw new Error(`Route ${id} has an invalid literal segment.`);
        return segment;
      })
      .join("\\/");
    const hiddenBy =
      surface === "browser" ? hiddenFeatureOf(hidden, path) : undefined;
    const frozen = Object.freeze({
      ...route,
      credential: routeCredentialOf(
        route.credential,
        surface,
        id,
        triggerSignatureRoutes,
        DEVICE_AUTH_ROUTE_IDS,
      ),
      surface,
      ...(hiddenBy === undefined ? {} : { hiddenBy }),
    });
    if (surface === "ee-only") {
      eeOnly.push(frozen);
      continue;
    }
    const literals = path
      .split("/")
      .filter((segment) => !PARAM.test(segment)).length;
    compiled.push({
      route: frozen,
      pattern: new RegExp(`^\\/${source}$`, "u"),
      literals,
      scoped: Object.freeze(scoped),
    });
  }
  checkChannelBindings(compiled.map((entry) => entry.route));
  for (const feature of hidden) {
    for (const prefix of feature.paths) {
      if (
        !compiled.some(
          (entry) =>
            entry.route.hiddenBy === feature.id &&
            (entry.route.path === prefix ||
              entry.route.path.startsWith(`${prefix}/`)),
        )
      ) {
        throw new Error(`Hidden path ${prefix} covers no browser route.`);
      }
    }
  }
  return Object.freeze({
    routes: Object.freeze(compiled.map((entry) => entry.route)),
    eeOnly: Object.freeze(eeOnly),
    hidden: Object.freeze(hidden),
    /** The browser route for this method and raw path, with the values a scope parameter must equal. */
    match(method, path) {
      const verb = String(method || "").toUpperCase();
      let best;
      for (const entry of compiled) {
        if (entry.route.method !== verb) continue;
        const found = entry.pattern.exec(path);
        if (found === null) continue;
        // A literal route wins over a parameterised one that also matches (a literal segment
        // next to a parameter in the same position).
        if (best !== undefined && entry.literals <= best.entry.literals)
          continue;
        best = { entry, found };
      }
      if (best === undefined) return undefined;
      return {
        route: best.entry.route,
        scoped: best.entry.scoped.map(([name, field]) => [
          field,
          best.found.groups?.[name] ?? "",
        ]),
      };
    },
  });
}

/** What the gateway enforces while no manifest is loaded: no route at all (fail closed). */
export const EMPTY_ROUTE_MANIFEST = Object.freeze({
  routes: Object.freeze([]),
  eeOnly: Object.freeze([]),
  hidden: Object.freeze([]),
  match() {
    return undefined;
  },
});

// Characters encodeURIComponent never encodes (RFC 3986 unreserved). Encoded, they could
// spell a manifest literal that the literal and parameter patterns do not see
// (an encoded first letter of a literal segment would match a parameter pattern, then decode
// to that literal upstream).
const UNRESERVED = /^[A-Za-z0-9\-._~]$/;

/**
 * The `%` rule and the structural path checks, applied before any route is
 * matched. `%20` and other encoded characters are accepted (a sandbox file named
 * `my file.txt` opens); an encoded slash, backslash, dot, percent sign, NUL or
 * other control character is refused, so an encoding can never introduce a new
 * segment, a dot segment or a double decode upstream. So is an encoded
 * unreserved character (it can only disguise a literal), and so is `#`, which a
 * URL parser on the way to EE would read as the start of a fragment and cut.
 */
export function pathEncodingAllowed(path) {
  if (
    typeof path !== "string" ||
    !path.startsWith("/") ||
    path.includes("\\") ||
    path.includes("//") ||
    path.includes("#") ||
    /[\u0000-\u001f\u007f]/u.test(path)
  )
    return false;
  if (path.split("/").some((segment) => segment === "." || segment === ".."))
    return false;
  for (
    let index = path.indexOf("%");
    index !== -1;
    index = path.indexOf("%", index + 1)
  ) {
    const hex = path.slice(index + 1, index + 3);
    if (!/^[0-9A-Fa-f]{2}$/.test(hex)) return false;
    const byte = Number.parseInt(hex, 16);
    if (
      byte === 0x2f ||
      byte === 0x5c ||
      byte === 0x2e ||
      byte === 0x25 ||
      byte < 0x20 ||
      byte === 0x7f
    )
      return false;
    if (UNRESERVED.test(String.fromCharCode(byte))) return false;
  }
  try {
    decodeURIComponent(path);
  } catch {
    return false;
  }
  return true;
}

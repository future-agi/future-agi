/* eslint-env node */
/* eslint-disable no-console */
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { parse } from "@babel/parser";
import traverseModule from "@babel/traverse";
import {
  API_SURFACE_CONTRACT,
  API_SURFACE_PATHS,
} from "../src/api/contracts/api-surface.generated.js";
import { API_CONTRACT_EXCEPTIONS } from "../src/api/contracts/api-contract-exceptions.js";

const traverse =
  typeof traverseModule === "function"
    ? traverseModule
    : typeof traverseModule?.default === "function"
      ? traverseModule.default
      : traverseModule?.default?.default;

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const frontendRoot = path.resolve(__dirname, "..");
const srcRoot = path.join(frontendRoot, "src");
const scriptsRoot = path.join(frontendRoot, "scripts");

const EXCEPTION_API_GROUPS = Object.values(API_CONTRACT_EXCEPTIONS)
  .map((entry) => entry?.group)
  .filter((groupName) => typeof groupName === "string" && groupName.length > 0);

const MANAGEMENT_API_GROUPS = Array.from(
  new Set([
    ...Object.keys(API_SURFACE_CONTRACT.groups).filter(
      (groupName) => groupName !== "root",
    ),
    ...EXCEPTION_API_GROUPS,
  ]),
).sort();
const API_PATH_RE = new RegExp(
  `^/(?:${MANAGEMENT_API_GROUPS.map((groupName) =>
    groupName.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"),
  ).join("|")})(?:/|$)`,
);

const ALLOWED_RAW_PATH_FILES = new Set([
  path.join("src", "api", "contracts", "api-surface.generated.js"),
  path.join("src", "api", "contracts", "openapi-contract.generated.js"),
  path.join("src", "utils", "axios.js"),
  path.join("scripts", "generate-api-surface-contract.mjs"),
  path.join("scripts", "generate-openapi-client.mjs"),
  path.join("scripts", "generate-openapi-contract.mjs"),
]);
const HTTP_CLIENT_METHODS = new Set([
  "delete",
  "get",
  "head",
  "options",
  "patch",
  "post",
  "put",
  "request",
]);
const HTTP_CLIENT_IDENTIFIERS = new Set(["fetch", "fetcher", "fetchWithPost"]);
const CONTRACTED_HELPERS = new Set(["apiPath", "uncontractedApiPath"]);

const extensions = new Set([".js", ".jsx", ".ts", ".tsx"]);
const MAX_RESOLUTION_DEPTH = 16;

function parseSource(source, rel) {
  try {
    return parse(source, {
      sourceType: "unambiguous",
      plugins: [
        "jsx",
        "typescript",
        "dts",
        "classProperties",
        "classPrivateProperties",
        "classPrivateMethods",
        "decorators-legacy",
        "dynamicImport",
        "importMeta",
      ],
    });
  } catch (error) {
    throw new Error(`Failed to parse ${rel}: ${error.message}`);
  }
}

function isObjectFreezeCall(node) {
  return (
    node.type === "CallExpression" &&
    node.callee?.type === "MemberExpression" &&
    node.callee.object?.type === "Identifier" &&
    node.callee.object.name === "Object" &&
    node.callee.property?.type === "Identifier" &&
    node.callee.property.name === "freeze" &&
    node.arguments.length === 1
  );
}

function unwrapExpression(node) {
  let current = node;
  while (current) {
    if (
      current.type === "ParenthesizedExpression" ||
      current.type === "TSAsExpression" ||
      current.type === "TSTypeAssertion" ||
      current.type === "TSNonNullExpression" ||
      current.type === "TSSatisfiesExpression"
    ) {
      current = current.expression;
      continue;
    }
    if (isObjectFreezeCall(current)) {
      current = current.arguments[0];
      continue;
    }
    break;
  }
  return current;
}

// apiPath() and uncontractedApiPath() are both validated by checkHelperCall,
// so a value derived from either one is not a raw path.
function isApiPathCallNode(node) {
  const unwrapped = unwrapExpression(node);
  return (
    unwrapped?.type === "CallExpression" &&
    unwrapped.callee?.type === "Identifier" &&
    CONTRACTED_HELPERS.has(unwrapped.callee.name)
  );
}

function getPropertyName(memberNode) {
  if (!memberNode || memberNode.type !== "MemberExpression") return null;
  if (!memberNode.computed && memberNode.property?.type === "Identifier") {
    return memberNode.property.name;
  }
  if (memberNode.computed && memberNode.property?.type === "StringLiteral") {
    return memberNode.property.value;
  }
  return null;
}

function staticStringValue(node) {
  const unwrapped = unwrapExpression(node);
  if (!unwrapped) return null;
  if (unwrapped.type === "StringLiteral") return unwrapped.value;
  if (unwrapped.type === "TemplateLiteral" && unwrapped.expressions.length === 0) {
    return (
      unwrapped.quasis[0]?.value?.cooked ??
      unwrapped.quasis[0]?.value?.raw ??
      ""
    );
  }
  return null;
}

function isApiPathDerived(node, scope, seen = new Set(), depth = 0) {
  if (!node || depth > MAX_RESOLUTION_DEPTH) return false;
  const unwrapped = unwrapExpression(node);
  if (!unwrapped) return false;
  if (isApiPathCallNode(unwrapped)) return true;

  if (unwrapped.type === "Identifier" && scope) {
    const binding = scope.getBinding(unwrapped.name);
    if (!binding || seen.has(binding.identifier)) return false;
    if (binding.path?.isVariableDeclarator() && binding.path.node.init) {
      const nextSeen = new Set(seen);
      nextSeen.add(binding.identifier);
      return isApiPathDerived(
        binding.path.node.init,
        binding.path.scope,
        nextSeen,
        depth + 1,
      );
    }
  }

  if (unwrapped.type === "MemberExpression") {
    const member = resolveObjectMember(unwrapped, scope, seen);
    if (member) {
      return isApiPathDerived(member.value, member.scope, member.seen, depth + 1);
    }
  }
  return false;
}

// Resolves ROUTES.key (or ROUTES["key"]) to the property of a local object
// literal, also when the literal is wrapped in Object.freeze().
function resolveObjectMember(memberNode, scope, seen) {
  if (!scope || memberNode?.type !== "MemberExpression") return null;
  if (memberNode.object?.type !== "Identifier") return null;
  const propName = getPropertyName(memberNode);
  if (!propName) return null;
  const binding = scope.getBinding(memberNode.object.name);
  if (!binding || seen.has(binding.identifier)) return null;
  if (!binding.path?.isVariableDeclarator()) return null;
  const init = unwrapExpression(binding.path.node.init);
  if (init?.type !== "ObjectExpression") return null;
  for (let i = init.properties.length - 1; i >= 0; i -= 1) {
    const prop = init.properties[i];
    if (prop.type !== "ObjectProperty" && prop.type !== "ObjectMethod") continue;
    const keyName =
      !prop.computed && prop.key?.type === "Identifier"
        ? prop.key.name
        : prop.key?.type === "StringLiteral"
          ? prop.key.value
          : null;
    if (keyName !== propName) continue;
    const nextSeen = new Set(seen);
    nextSeen.add(binding.identifier);
    return {
      value: prop.type === "ObjectMethod" ? prop : prop.value,
      scope: binding.path.scope,
      seen: nextSeen,
    };
  }
  return null;
}

function resolveArrayElements(node, scope, seen, depth) {
  const unwrapped = unwrapExpression(node);
  if (!unwrapped || depth > MAX_RESOLUTION_DEPTH) return null;

  if (unwrapped.type === "ArrayExpression") {
    const out = [];
    for (const el of unwrapped.elements) {
      if (!el) {
        out.push("");
        continue;
      }
      if (el.type === "SpreadElement") {
        const spread = resolveArrayElements(
          el.argument,
          scope,
          seen,
          depth + 1,
        );
        if (!spread) return null;
        out.push(...spread);
        continue;
      }
      const resolved = resolveExpressionPaths(el, scope, seen, depth + 1);
      if (resolved.length === 1) {
        out.push(resolved[0]);
      } else {
        out.push("<expr>");
      }
    }
    return out;
  }

  if (unwrapped.type === "Identifier" && scope) {
    const binding = scope.getBinding(unwrapped.name);
    if (!binding || seen.has(binding.identifier)) return null;
    if (binding.path?.isVariableDeclarator() && binding.path.node.init) {
      const nextSeen = new Set(seen);
      nextSeen.add(binding.identifier);
      return resolveArrayElements(
        binding.path.node.init,
        binding.path.scope,
        nextSeen,
        depth + 1,
      );
    }
  }

  if (
    unwrapped.type === "CallExpression" &&
    getPropertyName(unwrapped.callee) === "concat"
  ) {
    const base = resolveArrayElements(
      unwrapped.callee.object,
      scope,
      seen,
      depth + 1,
    );
    if (!base) return null;
    const combined = [...base];
    for (const arg of unwrapped.arguments) {
      const nested = resolveArrayElements(arg, scope, seen, depth + 1);
      if (nested) {
        combined.push(...nested);
      } else {
        const resolved = resolveExpressionPaths(arg, scope, seen, depth + 1);
        combined.push(resolved.length === 1 ? resolved[0] : "<expr>");
      }
    }
    return combined;
  }

  return null;
}

function extractReturnExpressions(fnNode) {
  if (!fnNode) return [];
  if (fnNode.type === "ArrowFunctionExpression" && fnNode.body.type !== "BlockStatement") {
    return [fnNode.body];
  }
  if (
    (fnNode.type === "ArrowFunctionExpression" ||
      fnNode.type === "FunctionExpression" ||
      fnNode.type === "FunctionDeclaration" ||
      fnNode.type === "ObjectMethod") &&
    fnNode.body?.type === "BlockStatement"
  ) {
    return fnNode.body.body
      .filter((stmt) => stmt.type === "ReturnStatement" && stmt.argument)
      .map((stmt) => stmt.argument);
  }
  return [];
}

function resolveReturnPaths(fnNode, scope, seen, depth) {
  const results = [];
  for (const retExpr of extractReturnExpressions(fnNode)) {
    results.push(...resolveExpressionPaths(retExpr, scope, seen, depth + 1));
  }
  return results;
}

export function resolveExpressionPaths(
  node,
  scope,
  seen = new Set(),
  depth = 0,
) {
  if (!node || depth > MAX_RESOLUTION_DEPTH) return [];
  const unwrapped = unwrapExpression(node);
  if (!unwrapped) return [];
  if (isApiPathDerived(unwrapped, scope, seen, depth)) return [];

  if (unwrapped.type === "StringLiteral") {
    return [unwrapped.value];
  }

  if (unwrapped.type === "TemplateLiteral") {
    if (unwrapped.expressions.length === 0) {
      return [
        unwrapped.quasis[0]?.value?.cooked ??
          unwrapped.quasis[0]?.value?.raw ??
          "",
      ];
    }
    const firstQuasi =
      unwrapped.quasis[0]?.value?.cooked ??
      unwrapped.quasis[0]?.value?.raw ??
      "";
    const firstExpr = unwrapped.expressions[0];
    if (firstQuasi === "" && isApiPathDerived(firstExpr, scope, seen, depth + 1)) {
      return [];
    }
    let assembled = firstQuasi;
    for (let i = 0; i < unwrapped.expressions.length; i += 1) {
      const exprResolved = resolveExpressionPaths(
        unwrapped.expressions[i],
        scope,
        seen,
        depth + 1,
      );
      if (exprResolved.length === 1) {
        assembled += exprResolved[0];
      } else if (i === 0 && firstQuasi === "") {
        // Dynamic base prefix like `${HOST_API}/...` is not a root-relative path.
        return [];
      } else {
        assembled += "<expr>";
      }
      assembled +=
        unwrapped.quasis[i + 1]?.value?.cooked ??
        unwrapped.quasis[i + 1]?.value?.raw ??
        "";
    }
    return [assembled];
  }

  if (unwrapped.type === "BinaryExpression" && unwrapped.operator === "+") {
    const leftPaths = resolveExpressionPaths(
      unwrapped.left,
      scope,
      seen,
      depth + 1,
    );
    if (!leftPaths.length) return [];
    const rightPaths = resolveExpressionPaths(
      unwrapped.right,
      scope,
      seen,
      depth + 1,
    );
    const results = [];
    for (const left of leftPaths) {
      if (rightPaths.length) {
        for (const right of rightPaths) {
          results.push(`${left}${right}`);
        }
      } else if (left.startsWith("/")) {
        results.push(`${left}<expr>`);
      }
    }
    return results;
  }

  if (unwrapped.type === "ConditionalExpression") {
    return [
      ...resolveExpressionPaths(unwrapped.consequent, scope, seen, depth + 1),
      ...resolveExpressionPaths(unwrapped.alternate, scope, seen, depth + 1),
    ];
  }

  if (unwrapped.type === "CallExpression") {
    const methodName = getPropertyName(unwrapped.callee);
    if (methodName === "join") {
      const sepArg = unwrapped.arguments[0];
      const sepCandidates = sepArg
        ? resolveExpressionPaths(sepArg, scope, seen, depth + 1)
        : [","];
      if (sepCandidates.length === 1) {
        const elements = resolveArrayElements(
          unwrapped.callee.object,
          scope,
          seen,
          depth + 1,
        );
        if (elements) {
          return [elements.join(sepCandidates[0])];
        }
      }
      return [];
    }

    if (methodName === "concat") {
      const basePaths = resolveExpressionPaths(
        unwrapped.callee.object,
        scope,
        seen,
        depth + 1,
      );
      if (basePaths.length === 1) {
        let assembled = basePaths[0];
        for (const arg of unwrapped.arguments) {
          const argPaths = resolveExpressionPaths(arg, scope, seen, depth + 1);
          assembled += argPaths.length === 1 ? argPaths[0] : "<expr>";
        }
        return [assembled];
      }
      return [];
    }

    if (unwrapped.callee?.type === "Identifier" && scope) {
      const binding = scope.getBinding(unwrapped.callee.name);
      if (binding && !seen.has(binding.identifier)) {
        const fnNode = binding.path?.isFunctionDeclaration()
          ? binding.path.node
          : binding.path?.isVariableDeclarator()
            ? unwrapExpression(binding.path.node.init)
            : null;
        const nextSeen = new Set(seen);
        nextSeen.add(binding.identifier);
        return resolveReturnPaths(fnNode, binding.path.scope, nextSeen, depth);
      }
    }

    // Local route helper objects: observeRoutes.ensure(id).
    if (unwrapped.callee?.type === "MemberExpression") {
      const member = resolveObjectMember(unwrapped.callee, scope, seen);
      if (member) {
        return resolveReturnPaths(
          unwrapExpression(member.value),
          member.scope,
          member.seen,
          depth,
        );
      }
    }
    return [];
  }

  // Local objects of string constants: ROUTES.sessionExchange.
  if (unwrapped.type === "MemberExpression") {
    const member = resolveObjectMember(unwrapped, scope, seen);
    if (member) {
      return resolveExpressionPaths(
        member.value,
        member.scope,
        member.seen,
        depth + 1,
      );
    }
    return [];
  }

  if (unwrapped.type === "Identifier" && scope) {
    const binding = scope.getBinding(unwrapped.name);
    if (!binding || seen.has(binding.identifier)) return [];
    if (binding.path?.isVariableDeclarator() && binding.path.node.init) {
      const nextSeen = new Set(seen);
      nextSeen.add(binding.identifier);
      return resolveExpressionPaths(
        binding.path.node.init,
        binding.path.scope,
        nextSeen,
        depth + 1,
      );
    }
  }

  return [];
}

function checkHelperCall(nodePath, rel, violations) {
  if (nodePath.node.callee?.type !== "Identifier") return;
  const calleeName = nodePath.node.callee.name;
  if (!CONTRACTED_HELPERS.has(calleeName)) return;

  const firstArg = nodePath.node.arguments[0];
  const value = staticStringValue(firstArg);
  const line =
    firstArg?.loc?.start?.line || nodePath.node.loc?.start?.line || 1;

  if (!value) {
    violations.push(
      `${rel}:${line}: ${calleeName} first argument must be a static path`,
    );
    return;
  }

  if (
    calleeName === "apiPath" &&
    !Object.prototype.hasOwnProperty.call(API_SURFACE_PATHS, value)
  ) {
    violations.push(
      `${rel}:${line}: apiPath target is not in generated Swagger surface: ${value}`,
    );
  }

  if (
    calleeName === "uncontractedApiPath" &&
    !Object.prototype.hasOwnProperty.call(API_CONTRACT_EXCEPTIONS, value)
  ) {
    violations.push(
      `${rel}:${line}: uncontractedApiPath target is not registered in api-contract-exceptions.js: ${value}`,
    );
  }
}

function isHttpClientCallExpression(node) {
  const callee = node.callee;
  if (callee?.type === "MemberExpression") {
    const propertyName = getPropertyName(callee);
    return Boolean(propertyName && HTTP_CLIENT_METHODS.has(propertyName));
  }
  if (callee?.type === "Identifier") {
    return HTTP_CLIENT_IDENTIFIERS.has(callee.name);
  }
  return false;
}

function collectUrlCandidatesFromConfigObject(objNode) {
  if (!objNode || objNode.type !== "ObjectExpression") return [];
  const targets = [];
  for (const prop of objNode.properties) {
    if (prop.type !== "ObjectProperty") continue;
    const keyName =
      !prop.computed && prop.key?.type === "Identifier"
        ? prop.key.name
        : prop.key?.type === "StringLiteral"
          ? prop.key.value
          : null;
    if (keyName === "url") {
      targets.push(prop.value);
    }
  }
  return targets;
}

function isRequestConfigCall(node) {
  const callee = node.callee;
  if (callee?.type === "Identifier" && /^axios/i.test(callee.name)) {
    return true;
  }
  if (callee?.type === "MemberExpression") {
    return getPropertyName(callee) === "request";
  }
  return false;
}

export function checkSource(source, rel = "<memory>") {
  const violations = [];
  const seenViolations = new Set();
  const ast = parseSource(source, rel);

  const recordViolation = (line, value) => {
    const entry = `${rel}:${line}: ${value}`;
    if (!seenViolations.has(entry)) {
      seenViolations.add(entry);
      violations.push(entry);
    }
  };

  traverse(ast, {
    CallExpression(nodePath) {
      checkHelperCall(nodePath, rel, violations);

      const isHttpCall = isHttpClientCallExpression(nodePath.node);
      const isReqConfig = isRequestConfigCall(nodePath.node);
      if (!isHttpCall && !isReqConfig) return;

      const candidateNodes = [];
      if (isHttpCall) {
        for (const arg of nodePath.node.arguments) {
          if (arg.type === "SpreadElement") continue;
          const unwrapped = unwrapExpression(arg);
          if (unwrapped?.type === "ObjectExpression" && isReqConfig) {
            candidateNodes.push(...collectUrlCandidatesFromConfigObject(unwrapped));
          } else {
            candidateNodes.push(arg);
          }
        }
      } else if (isReqConfig) {
        const firstArg = unwrapExpression(nodePath.node.arguments[0]);
        if (firstArg?.type === "ObjectExpression") {
          candidateNodes.push(...collectUrlCandidatesFromConfigObject(firstArg));
        }
      }

      for (const targetNode of candidateNodes) {
        if (isApiPathDerived(targetNode, nodePath.scope)) continue;
        const resolvedPaths = resolveExpressionPaths(targetNode, nodePath.scope);
        const line =
          targetNode.loc?.start?.line || nodePath.node.loc?.start?.line || 1;
        for (const value of resolvedPaths) {
          if (API_PATH_RE.test(value)) {
            recordViolation(line, value);
          }
        }
      }
    },
  });

  return violations;
}

export const checkSourceForViolations = checkSource;

function walk(dir, violations) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    const rel = path.relative(frontendRoot, full);

    if (entry.isDirectory()) {
      if (entry.name === "__tests__" || entry.name === "__mocks__") continue;
      if (rel === path.join("src", "generated")) continue;
      walk(full, violations);
      continue;
    }

    if (!extensions.has(path.extname(entry.name))) continue;
    if (entry.name.endsWith(".d.ts")) continue;
    if (ALLOWED_RAW_PATH_FILES.has(rel)) continue;

    const source = fs.readFileSync(full, "utf8");
    violations.push(...checkSource(source, rel));
  }
}

const isMain =
  process.argv[1] &&
  path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);

export function runApiSurfaceCheck() {
  const violations = [];
  walk(srcRoot, violations);
  walk(scriptsRoot, violations);
  return violations;
}

if (isMain) {
  const violations = runApiSurfaceCheck();
  if (violations.length) {
    console.error(
      [
        "Management API paths must go through apiPath() so they are checked against the generated Swagger surface.",
        ...violations,
      ].join("\n"),
    );
    process.exit(1);
  }
}

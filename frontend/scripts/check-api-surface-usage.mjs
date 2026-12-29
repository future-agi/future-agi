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
const HTTP_CLIENT_FUNCTIONS = new Set(["fetch", "fetcher", "fetchWithPost"]);

const extensions = new Set([".js", ".jsx", ".ts", ".tsx"]);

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

function unwrapExpr(node) {
  let current = node;
  while (current) {
    if (
      current.type === "TSAsExpression" ||
      current.type === "TSTypeAssertion" ||
      current.type === "TSSatisfiesExpression" ||
      current.type === "TSNonNullExpression" ||
      current.type === "ParenthesizedExpression"
    ) {
      current = current.expression;
      continue;
    }
    // Unwrap Object.freeze({...})
    if (
      current.type === "CallExpression" &&
      current.callee?.type === "MemberExpression" &&
      current.callee.object?.type === "Identifier" &&
      current.callee.object.name === "Object" &&
      current.callee.property?.type === "Identifier" &&
      current.callee.property.name === "freeze" &&
      current.arguments.length === 1
    ) {
      current = current.arguments[0];
      continue;
    }
    break;
  }
  return current;
}

function staticStringValue(node) {
  const unwrapped = unwrapExpr(node);
  if (!unwrapped) return null;
  if (unwrapped.type === "StringLiteral") return unwrapped.value;
  if (
    unwrapped.type === "TemplateLiteral" &&
    unwrapped.expressions.length === 0
  ) {
    return (
      unwrapped.quasis[0]?.value?.cooked ??
      unwrapped.quasis[0]?.value?.raw ??
      ""
    );
  }
  return null;
}

function isContractedHelperCall(node) {
  const unwrapped = unwrapExpr(node);
  return (
    unwrapped?.type === "CallExpression" &&
    unwrapped.callee?.type === "Identifier" &&
    (unwrapped.callee.name === "apiPath" ||
      unwrapped.callee.name === "uncontractedApiPath")
  );
}

function getPropertyKeyName(prop) {
  if (!prop || prop.computed) return null;
  if (prop.key?.type === "Identifier") return prop.key.name;
  if (prop.key?.type === "StringLiteral") return prop.key.value;
  return null;
}

function resolveExpressionToPath(node, env, depth = 0) {
  if (!node || depth > 8) return null;
  const current = unwrapExpr(node);
  if (!current) return null;

  if (isContractedHelperCall(current)) return null;

  if (current.type === "StringLiteral") {
    return current.value;
  }

  if (current.type === "Identifier") {
    if (env.contractedBindings.has(current.name)) return null;
    if (env.stringBindings.has(current.name)) {
      return env.stringBindings.get(current.name);
    }
    return null;
  }

  if (current.type === "TemplateLiteral") {
    let out = "";
    for (let i = 0; i < current.quasis.length; i += 1) {
      out +=
        current.quasis[i]?.value?.cooked ?? current.quasis[i]?.value?.raw ?? "";
      if (i < current.expressions.length) {
        const exprVal = resolveExpressionToPath(
          current.expressions[i],
          env,
          depth + 1,
        );
        out += exprVal !== null ? exprVal : "{param}";
      }
    }
    return out;
  }

  if (current.type === "BinaryExpression" && current.operator === "+") {
    const left = resolveExpressionToPath(current.left, env, depth + 1);
    const right = resolveExpressionToPath(current.right, env, depth + 1);
    if (left !== null && right !== null) return left + right;
    if (left !== null) return `${left}{param}`;
    return null;
  }

  // Catch array-join path splitting: ["", "accounts", "omega", "session-exchange", ""].join("/")
  if (
    current.type === "CallExpression" &&
    current.callee?.type === "MemberExpression" &&
    !current.callee.computed &&
    current.callee.property?.type === "Identifier" &&
    current.callee.property.name === "join" &&
    current.callee.object?.type === "ArrayExpression"
  ) {
    const sepNode = current.arguments[0];
    const sep = sepNode ? staticStringValue(sepNode) : ",";
    if (sep !== null) {
      const parts = [];
      for (const el of current.callee.object.elements) {
        if (!el || el.type === "SpreadElement") return null;
        const resolved = resolveExpressionToPath(el, env, depth + 1);
        parts.push(resolved !== null ? resolved : "{param}");
      }
      return parts.join(sep);
    }
  }

  // Catch member lookup on local object of string constants: ROUTES.sessionExchange
  if (
    current.type === "MemberExpression" &&
    !current.computed &&
    current.object?.type === "Identifier" &&
    current.property?.type === "Identifier"
  ) {
    const key = `${current.object.name}.${current.property.name}`;
    if (env.contractedBindings.has(key)) return null;
    if (env.stringBindings.has(key)) return env.stringBindings.get(key);
    return null;
  }

  // Catch calls to local route builder helpers: observeRoutes.ensure(id) or ensureRoute(id)
  if (current.type === "CallExpression") {
    if (current.callee?.type === "Identifier") {
      const fnName = current.callee.name;
      if (env.contractedFunctions.has(fnName)) return null;
      if (env.rawPathFunctions.has(fnName)) {
        return env.rawPathFunctions.get(fnName);
      }
    } else if (
      current.callee?.type === "MemberExpression" &&
      !current.callee.computed &&
      current.callee.object?.type === "Identifier" &&
      current.callee.property?.type === "Identifier"
    ) {
      const key = `${current.callee.object.name}.${current.callee.property.name}`;
      if (env.contractedFunctions.has(key)) return null;
      if (env.rawPathFunctions.has(key)) {
        return env.rawPathFunctions.get(key);
      }
    }
  }

  return null;
}

function getFunctionReturnExpr(fnNode) {
  if (!fnNode) return null;
  if (fnNode.type === "ArrowFunctionExpression") {
    if (fnNode.body.type !== "BlockStatement") return fnNode.body;
    const ret = fnNode.body.body.find((stmt) => stmt.type === "ReturnStatement");
    return ret?.argument || null;
  }
  if (fnNode.type === "FunctionExpression" || fnNode.type === "FunctionDeclaration") {
    const ret = fnNode.body?.body?.find((stmt) => stmt.type === "ReturnStatement");
    return ret?.argument || null;
  }
  return null;
}

function collectBindings(ast) {
  const env = {
    stringBindings: new Map(),
    contractedBindings: new Set(),
    rawPathFunctions: new Map(),
    contractedFunctions: new Set(),
  };

  function recordBinding(name, initNode) {
    const init = unwrapExpr(initNode);
    if (!init) return;

    if (isContractedHelperCall(init)) {
      env.contractedBindings.add(name);
      return;
    }

    if (
      init.type === "ArrowFunctionExpression" ||
      init.type === "FunctionExpression"
    ) {
      const retExpr = getFunctionReturnExpr(init);
      if (retExpr) {
        if (isContractedHelperCall(retExpr)) {
          env.contractedFunctions.add(name);
        } else {
          const resolved = resolveExpressionToPath(retExpr, env);
          if (resolved !== null) {
            env.rawPathFunctions.set(name, resolved);
          }
        }
      }
      return;
    }

    if (init.type === "ObjectExpression") {
      for (const prop of init.properties) {
        if (prop.type !== "ObjectProperty" && prop.type !== "ObjectMethod") {
          continue;
        }
        const propName = getPropertyKeyName(prop);
        if (!propName) continue;
        const qualified = `${name}.${propName}`;
        if (prop.type === "ObjectMethod") {
          const ret = prop.body?.body?.find(
            (stmt) => stmt.type === "ReturnStatement",
          )?.argument;
          if (ret) {
            if (isContractedHelperCall(ret)) {
              env.contractedFunctions.add(qualified);
            } else {
              const resolved = resolveExpressionToPath(ret, env);
              if (resolved !== null) {
                env.rawPathFunctions.set(qualified, resolved);
              }
            }
          }
          continue;
        }
        const val = unwrapExpr(prop.value);
        if (!val) continue;
        if (isContractedHelperCall(val)) {
          env.contractedBindings.add(qualified);
        } else if (
          val.type === "ArrowFunctionExpression" ||
          val.type === "FunctionExpression"
        ) {
          const retExpr = getFunctionReturnExpr(val);
          if (retExpr) {
            if (isContractedHelperCall(retExpr)) {
              env.contractedFunctions.add(qualified);
            } else {
              const resolved = resolveExpressionToPath(retExpr, env);
              if (resolved !== null) {
                env.rawPathFunctions.set(qualified, resolved);
              }
            }
          }
        } else {
          const resolved = resolveExpressionToPath(val, env);
          if (resolved !== null) {
            env.stringBindings.set(qualified, resolved);
          }
        }
      }
      return;
    }

    const resolved = resolveExpressionToPath(init, env);
    if (resolved !== null) {
      env.stringBindings.set(name, resolved);
    }
  }

  // Two passes so forward-referenced constants resolve cleanly.
  for (let pass = 0; pass < 2; pass += 1) {
    traverse(ast, {
      VariableDeclarator(nodePath) {
        if (nodePath.node.id?.type !== "Identifier") return;
        recordBinding(nodePath.node.id.name, nodePath.node.init);
      },
      FunctionDeclaration(nodePath) {
        if (!nodePath.node.id?.name) return;
        const retExpr = getFunctionReturnExpr(nodePath.node);
        if (!retExpr) return;
        if (isContractedHelperCall(retExpr)) {
          env.contractedFunctions.add(nodePath.node.id.name);
        } else {
          const resolved = resolveExpressionToPath(retExpr, env);
          if (resolved !== null) {
            env.rawPathFunctions.set(nodePath.node.id.name, resolved);
          }
        }
      },
    });
  }

  return env;
}

function checkHelperCall(nodePath, rel, violations) {
  if (nodePath.node.callee?.type !== "Identifier") return;
  const calleeName = nodePath.node.callee.name;
  if (calleeName !== "apiPath" && calleeName !== "uncontractedApiPath") return;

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

function getHttpCallMethod(callNode) {
  const callee = callNode.callee;
  if (callee?.type === "MemberExpression") {
    const property = callee.property;
    const propertyName = property?.name || property?.value;
    if (HTTP_CLIENT_METHODS.has(propertyName)) {
      return propertyName;
    }
    return null;
  }
  if (
    callee?.type === "Identifier" &&
    HTTP_CLIENT_FUNCTIONS.has(callee.name)
  ) {
    return callee.name;
  }
  return null;
}

function extractHttpTargetNodes(callNode, methodName) {
  const targets = [];
  const firstArg = callNode.arguments[0];
  if (!firstArg) return targets;

  if (methodName === "request" && firstArg.type === "ObjectExpression") {
    for (const prop of firstArg.properties) {
      if (
        prop.type === "ObjectProperty" &&
        getPropertyKeyName(prop) === "url"
      ) {
        targets.push(prop.value);
      }
    }
    return targets;
  }

  targets.push(firstArg);
  return targets;
}

export function checkSourceForViolations(source, rel = "<memory>") {
  const violations = [];
  const ast = parseSource(source, rel);
  const env = collectBindings(ast);

  traverse(ast, {
    CallExpression(nodePath) {
      checkHelperCall(nodePath, rel, violations);

      const methodName = getHttpCallMethod(nodePath.node);
      if (!methodName) return;

      for (const targetNode of extractHttpTargetNodes(
        nodePath.node,
        methodName,
      )) {
        if (isContractedHelperCall(targetNode)) continue;
        const resolved = resolveExpressionToPath(targetNode, env);
        if (!resolved || !API_PATH_RE.test(resolved)) continue;
        const loc = targetNode.loc?.start || nodePath.node.loc?.start;
        const line = loc?.line || 1;
        violations.push(`${rel}:${line}: ${resolved}`);
      }
    },
  });

  return violations;
}

export function runApiSurfaceCheck() {
  const violations = [];

  function walk(dir) {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      const rel = path.relative(frontendRoot, full);

      if (entry.isDirectory()) {
        if (entry.name === "__tests__" || entry.name === "__mocks__") continue;
        if (rel === path.join("src", "generated")) continue;
        walk(full);
        continue;
      }

      if (!extensions.has(path.extname(entry.name))) continue;
      if (entry.name.endsWith(".d.ts")) continue;
      if (ALLOWED_RAW_PATH_FILES.has(rel)) continue;

      const source = fs.readFileSync(full, "utf8");
      violations.push(...checkSourceForViolations(source, rel));
    }
  }

  walk(srcRoot);
  walk(scriptsRoot);
  return violations;
}

const isMain =
  process.argv[1] &&
  path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);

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

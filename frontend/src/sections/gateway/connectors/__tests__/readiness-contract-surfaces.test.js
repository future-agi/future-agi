import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { parse } from "@babel/parser";
import traverseModule from "@babel/traverse";
import { expect, it } from "vitest";

const traverse = traverseModule.default ?? traverseModule;
const surfaces = [
  "IntegrationsSection.jsx",
  "components/IntegrationsGrid.jsx",
  "components/IntegrationsFilterBar.jsx",
  "components/AppDetailDrawer.jsx",
  "components/MCPOAuthApp.jsx",
  "components/SignInAccounts.jsx",
  "components/AccessControl.jsx",
  "components/TryTool.jsx",
  "readiness-cutover.js",
  "components/MyConnections.jsx",
];
const legacyHelpers = new Set(["appStatus", "isConnected"]);
const sourceFor = (file) =>
  readFileSync(
    resolve(dirname(fileURLToPath(import.meta.url)), "..", file),
    "utf8",
  );

function propertyName(key, computed = false) {
  if (!computed && key.isIdentifier()) return key.node.name;
  const { confident, value } = key.evaluate();
  return confident ? value : undefined;
}

function conjunctionRoot(operand) {
  let root = operand;
  while (root.parentPath.isLogicalExpression({ operator: "&&" })) {
    root = root.parentPath;
  }
  return root === operand ? null : root.parentPath;
}

function isWriteVeto(file, read) {
  if (!read.isMemberExpression() || read.node.computed) return false;
  const receiver = read.get("object");
  const check = read.parentPath;
  if (
    file === "components/AppDetailDrawer.jsx" &&
    receiver.isIdentifier({ name: "server" }) &&
    check.isUnaryExpression({ operator: "!" })
  ) {
    // canTrySharedSignIn: veto a speculative shared start if a grant may exist.
    const root = conjunctionRoot(check);
    return (
      root?.isReturnStatement() &&
      root.getFunctionParent()?.node.id?.name === "canTrySharedSignIn"
    );
  }
  if (
    file === "components/MyConnections.jsx" &&
    receiver.isIdentifier({ name: "connection" }) &&
    check.isBinaryExpression({ operator: "!==" }) &&
    read.key === "left" &&
    check.get("right").isBooleanLiteral({ value: true })
  ) {
    // offerConnect: suppress a repeat start for an already-connected own row.
    const root = conjunctionRoot(check);
    return (
      root?.isVariableDeclarator() &&
      root.get("id").isIdentifier({ name: "offerConnect" })
    );
  }
  return false;
}

function legacyReads(file, source) {
  const reads = [];
  let vetoSeen = false;
  const record = (path, name) => {
    reads.push({ name, line: path.node.loc.start.line });
  };
  traverse(parse(source, { sourceType: "module", plugins: ["jsx"] }), {
    ReferencedIdentifier(path) {
      const { name } = path.node;
      const binding = path.scope.getBinding(name)?.path;
      if (binding?.isImportSpecifier()) {
        const imported = propertyName(binding.get("imported"));
        if (legacyHelpers.has(imported)) record(path, imported);
      } else if (!binding && legacyHelpers.has(name)) {
        record(path, name);
      } else if (
        binding?.isImportNamespaceSpecifier() &&
        /(?:^|\/)catalog-model(?:\.js)?$/.test(
          binding.parentPath.node.source.value,
        )
      ) {
        // Require a named catalog-model import so the helper remains visible.
        record(path, "catalog-model namespace");
      }
    },
    "MemberExpression|OptionalMemberExpression"(path) {
      if (
        propertyName(path.get("property"), path.node.computed) !== "connected"
      )
        return;
      if (
        path.key === "left" &&
        path.parentPath.isAssignmentExpression({ operator: "=" })
      )
        return;
      // Do not guess the receiver name: aliases and nested chains can hide it.
      if (!vetoSeen && isWriteVeto(file, path)) {
        vetoSeen = true;
      } else {
        record(path, "connected");
      }
    },
    ObjectProperty(path) {
      if (
        path.parentPath.isObjectPattern() &&
        propertyName(path.get("key"), path.node.computed) === "connected"
      )
        record(path, "connected");
    },
  });
  return reads;
}

it.each(surfaces)("%s has no legacy readiness reads", (file) => {
  expect(legacyReads(file, sourceFor(file))).toEqual([]);
});

it.each([
  ["direct helper call", `appStatus(app);`, "appStatus"],
  [
    "predicate passed as a callback",
    `import { isConnected } from "../catalog-model"; apps.some(isConnected);`,
    "isConnected",
  ],
  [
    "aliased helper reference",
    `import { appStatus as legacyStatus } from "../catalog-model"; const select = legacyStatus;`,
    "appStatus",
  ],
  [
    "catalog-model namespace alias",
    `import * as catalogModel from "../catalog-model"; const model = catalogModel; model.isConnected(app);`,
    "catalog-model namespace",
  ],
  ["dotted property", `app.connected;`, "connected"],
  ["optional nested property", `app.servers?.[0]?.connected;`, "connected"],
  ["optional server property", `server?.connected;`, "connected"],
  ["bracket property", `account["connected"];`, "connected"],
  ["optional bracket property", `app?.["connected"];`, "connected"],
  [
    "destructured server property",
    `const { connected } = server;`,
    "connected",
  ],
  [
    "nested aliased property pattern",
    `const { servers: [{ ["connected"]: ready }] } = app;`,
    "connected",
  ],
  [
    "shared start veto copied outside its return",
    `!server.connected && true;`,
    "connected",
  ],
])("rejects an in-memory mutation: %s", (_case, mutation, name) => {
  const file = "components/AppDetailDrawer.jsx";
  expect(legacyReads(file, `${sourceFor(file)}\n${mutation}`)).toEqual([
    { name, line: expect.any(Number) },
  ]);
});

it("rejects an own-account start veto copied outside its initializer", () => {
  const file = "components/MyConnections.jsx";
  const changed = `${sourceFor(file)}\nconnection.connected !== true && true;`;
  expect(legacyReads(file, changed)).toEqual([
    { name: "connected", line: expect.any(Number) },
  ]);
});

import test from "node:test";
import assert from "node:assert/strict";
import { decideRoute, decideIdentity } from "../src/routes.mjs";
import { fixtureManifest } from "./helpers.mjs";

const WORKSPACE_HALT = "/workspace/x-fixture/halt/workspace";
const ORGANIZATION_HALT = "/workspace/x-fixture/halt/organization";

const manifest = fixtureManifest((raw) => {
  const workspace = raw.routes.find(({ path }) => path === WORKSPACE_HALT);
  const organization = raw.routes.find(
    ({ path }) => path === ORGANIZATION_HALT,
  );
  // A workspace grant is separate from the organization role: exercise a member-floor route.
  workspace.role = "member";
  raw.routes.push(
    { ...workspace, path: `${WORKSPACE_HALT}/x-reopen` },
    {
      ...workspace,
      method: "GET",
      path: `${WORKSPACE_HALT}/x-state`,
      body: "none",
      timeout: "read",
      rate: "read",
    },
    {
      ...workspace,
      method: "GET",
      path: `${WORKSPACE_HALT}/x-receipts/{id}`,
      body: "none",
      timeout: "read",
      rate: "read",
    },
    { ...organization, path: `${ORGANIZATION_HALT}/x-reopen` },
  );
  return raw;
});

test("host workspace emergency authority is exact-route only and does not raise the role cap", () => {
  const member = {
    role: "member",
    auth_method: "session",
    org_id: "org-a",
    workspace_id: "ws-a",
    emergency_control: "workspace",
  };
  for (const [method, path] of [
    ["GET", `${WORKSPACE_HALT}/x-state`],
    ["GET", `${WORKSPACE_HALT}/x-receipts/receipt-123`],
    ["POST", WORKSPACE_HALT],
    ["POST", `${WORKSPACE_HALT}/x-reopen`],
  ]) {
    const decision = decideRoute(method, path, manifest);
    assert.equal(decision.allowed, true, `${method} ${path}`);
    assert.equal(decideIdentity(decision, member).allowed, true, path);
    assert.equal(
      decideIdentity(decision, { ...member, emergency_control: undefined })
        .allowed,
      false,
      path,
    );
    assert.equal(
      decideIdentity(decision, { ...member, auth_method: "api_key" }).allowed,
      false,
      path,
    );
  }
  for (const path of [ORGANIZATION_HALT, `${ORGANIZATION_HALT}/x-reopen`]) {
    const decision = decideRoute("POST", path, manifest);
    assert.equal(decision.allowed, true, path);
    assert.equal(decideIdentity(decision, member).allowed, false, path);
    assert.equal(
      decideIdentity(decision, { ...member, emergency_control: "organization" })
        .allowed,
      false,
      path,
    );
    assert.equal(
      decideIdentity(decision, { ...member, role: "admin" }).allowed,
      false,
      path,
    );
    assert.equal(
      decideIdentity(decision, {
        ...member,
        role: "admin",
        emergency_control: "organization",
      }).allowed,
      true,
      path,
    );
  }
  const ordinaryAdminWrite = decideRoute(
    "PUT",
    "/workspace/x-fixture/beta/item-1",
    manifest,
  );
  assert.equal(ordinaryAdminWrite.allowed, true);
  assert.equal(decideIdentity(ordinaryAdminWrite, member).allowed, false);
});

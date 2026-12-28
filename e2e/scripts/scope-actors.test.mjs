import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { registerHooks } from "node:module";
import test from "node:test";
import { request as playwrightRequest } from "@playwright/test";
import ts from "typescript";
import { passwordRefusal } from "./password-rules.mjs";

// The real scope-actors.ts and the lib modules it imports; only the API
// request contexts it opens are faked. As in provisioning.test.mjs, lib
// modules import each other without an extension and use parameter
// properties, so resolve to .ts and compile with E2E's TypeScript.
const lib = new URL("../lib/", import.meta.url).href;
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (context.parentURL?.startsWith(lib) && /^\.\.?\/[^.]+$/.test(specifier))
      return nextResolve(`${specifier}.ts`, context);
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    const loaded = nextLoad(url, context);
    if (!url.startsWith(lib) || !url.endsWith(".ts")) return loaded;
    return {
      ...loaded,
      format: "module",
      source: ts.transpileModule(String(loaded.source), {
        compilerOptions: {
          target: ts.ScriptTarget.ES2022,
          module: ts.ModuleKind.ESNext,
        },
      }).outputText,
    };
  },
});
// ScopeActors runs only against a stack on localhost.
process.env.E2E_API_URL = "http://localhost:8100";
process.env.E2E_APP_URL = "http://localhost:3100";
const { ScopeActors } = await import("../lib/scope-actors.ts");

// Shaped like the fixture's own prefix: e2e-h1-<worker>-<base36 time>.
const PREFIX = "e2e-h1-3-mf3k2p9q";
// ScopeActors decodes replies from text(), as provisioning.test.mjs fakes it.
const answer = (status, body) => ({
  status: () => status,
  json: async () => body,
  text: async () => JSON.stringify(body),
});

// A backend for ScopeActors.provision() and provisionTwoOrganizationMember().
// Owners come from `owner`. New-user invitations are accepted via
// /accounts/accept-invitation/{uid}/{token}/; existing-user invitations require
// explicit acceptance via /accounts/organization/invite/accept/ rather than
// auto-accepting on GET /accounts/organizations/.
function backend({ uuidIds = false } = {}) {
  const users = new Map(); // access token -> /accounts/user-info/ body (plus orgs set)
  const usersByEmail = new Map(); // email -> user record
  const invites = new Map(); // uid in the invite link -> invited account
  const existingInvites = new Map(); // token -> { email, organizationId, level, accepted }
  const accepted = [];
  const explicitAccepted = [];
  const send = async (url, { method, data, headers, params }) => {
    const parsed = new URL(url);
    const path = parsed.pathname;
    const caller = users.get(headers?.Authorization?.replace(/^Bearer /, ""));
    if (method === "GET" && path === "/accounts/user-info/") {
      if (!caller) return answer(401, { detail: "no session" });
      const selectedOrg = headers?.["X-Organization-Id"] ?? caller.organization.id;
      if (caller.organizations && !caller.organizations.has(selectedOrg)) {
        return answer(403, { detail: "Access denied to this organization" });
      }
      return answer(200, {
        ...caller,
        organization: { id: selectedOrg },
      });
    }
    if (method === "GET" && path === "/accounts/organizations/") {
      if (!caller) return answer(401, { detail: "no session" });
      const orgs = [...(caller.organizations ?? new Set([caller.organization.id]))];
      return answer(200, { result: { organizations: orgs.map((id) => ({ id })) } });
    }
    if (method === "POST" && path === "/accounts/workspaces/") {
      const workspace = {
        id: uuidIds ? randomUUID() : "workspace-empty",
        name: data.name,
      };
      return answer(201, {
        result: { workspace, failed_users: [], other_org_users: [] },
      });
    }
    if (method === "POST" && path === "/accounts/organization/invite/") {
      const [email] = data.emails;
      const existing = usersByEmail.get(email);
      if (existing) {
        const token = `existing-tok-${existingInvites.size + 1}`;
        existingInvites.set(token, {
          email,
          organizationId: caller.organization.id,
          level: data.org_level,
          accepted: false,
        });
        return answer(200, { result: { invited: [email] } });
      }
      const id = `uid-${invites.size + 1}`;
      invites.set(id, {
        email,
        level: data.org_level,
        organization: caller.organization,
      });
      const link = `http://localhost:3100/auth/jwt/invitation/accept/${id}/token/`;
      return answer(200, {
        result: { invited: [email], invites: [{ email, invite_link: link }] },
      });
    }
    if (method === "GET" && path === "/accounts/e2e/existing-user-invite-token/") {
      if (!caller) return answer(401, { detail: "no session" });
      // Mirror accounts/services/scope_selection.py:explicit_scope_id rejecting
      // an `organization_id` query param that differs from X-Organization-Id.
      const queryOrg = params?.organization_id ?? parsed.searchParams.get("organization_id");
      const headerOrg = headers?.["X-Organization-Id"];
      if (queryOrg && headerOrg && queryOrg !== headerOrg) {
        return answer(403, { code: "tenant_selection_unavailable" });
      }
      const orgId =
        params?.target_organization_id ?? parsed.searchParams.get("target_organization_id");
      const entry = [...existingInvites.entries()].find(
        ([, inv]) =>
          inv.email === caller.email && inv.organizationId === orgId && !inv.accepted,
      );
      return entry
        ? answer(200, { token: entry[0] })
        : answer(404, { error: "No pending invite found" });
    }
    if (path === "/accounts/organization/invite/accept/") {
      if (!caller) return answer(401, { detail: "no session" });
      const token =
        method === "GET"
          ? (params?.token ?? parsed.searchParams.get("token"))
          : data?.token;
      const inv = token && existingInvites.get(token);
      if (!inv || inv.accepted || inv.email !== caller.email) {
        return answer(400, { detail: "Invitation link is invalid or has expired." });
      }
      if (method === "GET") {
        return answer(200, {
          valid: true,
          invite_id: randomUUID(),
          organization_id: inv.organizationId,
          org_name: "Org B",
          email: caller.email,
          invited_by: "Owner B",
        });
      }
      if (method === "POST") {
        inv.accepted = true;
        caller.organizations.add(inv.organizationId);
        explicitAccepted.push({ email: caller.email, organizationId: inv.organizationId, token });
        return answer(200, {
          accepted: true,
          invite_id: randomUUID(),
          organization_id: inv.organizationId,
          org_name: "Org B",
        });
      }
    }
    const uid = path.match(/^\/accounts\/accept-invitation\/([^/]+)\/token\/$/)?.[1];
    const invite = uid && invites.get(uid);
    if (invite && method === "GET")
      return answer(200, { valid: true, email: invite.email, org_name: "E2E" });
    if (invite && method === "POST") {
      const refusal = passwordRefusal(data.new_password, invite.email);
      if (refusal) return answer(400, { message: refusal });
      accepted.push({ email: invite.email, ...data });
      // ScopeActors accepts only canonical UUID user ids (scopeId).
      const record = {
        id: randomUUID(),
        email: invite.email,
        organization: invite.organization,
        org_level: invite.level,
        organizations: new Set([invite.organization.id]),
      };
      users.set(`access-${uid}`, record);
      usersByEmail.set(invite.email, record);
      return answer(200, { access: `access-${uid}`, refresh: `refresh-${uid}` });
    }
    return answer(404, { detail: `${method} ${path}` });
  };
  return {
    accepted,
    explicitAccepted,
    // Every API request context ScopeActors opens. It only sends with fetch.
    open: async () => ({ fetch: send, dispose: async () => {} }),
    owner: async (_req, label) => {
      const access = `access-${label}`;
      const organizationId = uuidIds ? randomUUID() : `organization-${label}`;
      const workspaceId = uuidIds ? randomUUID() : `workspace-${label}`;
      const actor = {
        email: `e2e-${label}@futureagi.com`,
        password: "not-used-by-scope-actors",
        tokens: { access, refresh: `refresh-${label}` },
        organizationId,
        workspaceId,
        apiKey: "key",
        secretKey: "secret",
        api: {},
      };
      const record = {
        id: randomUUID(),
        email: actor.email,
        organization: { id: actor.organizationId },
        organizations: new Set([actor.organizationId]),
      };
      users.set(access, record);
      usersByEmail.set(actor.email, record);
      return actor;
    },
  };
}

test("each invited member sets a password the backend accepts for their email", async (t) => {
  const stack = backend();
  t.mock.method(playwrightRequest, "newContext", stack.open);
  const scopes = new ScopeActors(PREFIX, stack.owner);
  t.after(() => scopes.dispose());
  await scopes.provision();
  assert.deepEqual(
    stack.accepted.map((item) => item.email),
    [`${PREFIX}-member@futureagi.com`, `${PREFIX}-viewer@futureagi.com`],
  );
  for (const item of stack.accepted) {
    assert.equal(item.repeat_password, item.new_password);
    assert.equal(passwordRefusal(item.new_password, item.email), null);
  }
  assert.equal(scopes.member.email, `${PREFIX}-member@futureagi.com`);
  assert.equal(scopes.viewer.email, `${PREFIX}-viewer@futureagi.com`);
});

test("provisionTwoOrganizationMember explicitly accepts the existing-user invite token", async (t) => {
  const stack = backend({ uuidIds: true });
  t.mock.method(playwrightRequest, "newContext", stack.open);
  const scopes = new ScopeActors(PREFIX, stack.owner);
  t.after(() => scopes.dispose());
  await scopes.provision();
  const { a, b, foreign } = await scopes.provisionTwoOrganizationMember();
  assert.equal(a.userId, b.userId);
  assert.equal(b.organizationId, scopes.ownerB.organizationId);
  assert.notEqual(foreign.organizationId, a.organizationId);
  assert.equal(stack.explicitAccepted.length, 1);
  assert.equal(stack.explicitAccepted[0].email, a.email);
  assert.equal(stack.explicitAccepted[0].organizationId, b.organizationId);
  const receiptPaths = scopes.receipts.map((r) => `${r.method} ${r.path}`);
  assert.ok(receiptPaths.includes("GET /accounts/e2e/existing-user-invite-token/"));
  assert.ok(receiptPaths.includes("GET /accounts/organization/invite/accept/"));
  assert.ok(receiptPaths.includes("POST /accounts/organization/invite/accept/"));
  assert.ok(
    !JSON.stringify(scopes.evidence()).includes(stack.explicitAccepted[0].token),
    "invite token must never appear in ScopeActors evidence",
  );
});

test("the check refuses a password built from the invited email", () => {
  assert.equal(
    passwordRefusal(`H1-${PREFIX}-member!`, `${PREFIX}-member@futureagi.com`),
    "too similar to the email",
  );
});

import assert from "node:assert/strict";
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
const answer = (status, body) => ({
  status: () => status,
  json: async () => body,
});

// A backend for ScopeActors.provision(). Owners come from `owner`. An
// invitation is accepted as accounts/views/signup.py accept_invitation_mail
// accepts it, which checks the new password against the invited account.
function backend() {
  const users = new Map(); // access token -> /accounts/user-info/ body
  const invites = new Map(); // uid in the invite link -> invited account
  const accepted = [];
  const send = async (url, { method, data, headers }) => {
    const path = new URL(url).pathname;
    const caller = users.get(headers?.Authorization?.replace(/^Bearer /, ""));
    if (method === "GET" && path === "/accounts/user-info/")
      return caller ? answer(200, caller) : answer(401, { detail: "no session" });
    if (method === "POST" && path === "/accounts/workspaces/") {
      const workspace = { id: "workspace-empty", name: data.name };
      return answer(201, {
        result: { workspace, failed_users: [], other_org_users: [] },
      });
    }
    if (method === "POST" && path === "/accounts/organization/invite/") {
      const [email] = data.emails;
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
    const uid = path.match(/^\/accounts\/accept-invitation\/([^/]+)\/token\/$/)?.[1];
    const invite = uid && invites.get(uid);
    if (invite && method === "GET")
      return answer(200, { valid: true, email: invite.email, org_name: "E2E" });
    if (invite && method === "POST") {
      const refusal = passwordRefusal(data.new_password, invite.email);
      if (refusal) return answer(400, { message: refusal });
      accepted.push({ email: invite.email, ...data });
      users.set(`access-${uid}`, {
        id: `user-${uid}`,
        email: invite.email,
        organization: invite.organization,
        org_level: invite.level,
      });
      return answer(200, { access: `access-${uid}`, refresh: `refresh-${uid}` });
    }
    return answer(404, { detail: `${method} ${path}` });
  };
  return {
    accepted,
    // Every API request context ScopeActors opens. It only sends with fetch.
    open: async () => ({ fetch: send, dispose: async () => {} }),
    owner: async (_req, label) => {
      const access = `access-${label}`;
      const actor = {
        email: `e2e-${label}@futureagi.com`,
        password: "not-used-by-scope-actors",
        tokens: { access, refresh: `refresh-${label}` },
        organizationId: `organization-${label}`,
        workspaceId: `workspace-${label}`,
        apiKey: "key",
        secretKey: "secret",
        api: {},
      };
      users.set(access, {
        id: `user-${label}`,
        email: actor.email,
        organization: { id: actor.organizationId },
      });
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

test("the check refuses a password built from the invited email", () => {
  assert.equal(
    passwordRefusal(`H1-${PREFIX}-member!`, `${PREFIX}-member@futureagi.com`),
    "too similar to the email",
  );
});

test("owners with userId from provisionActor skip duplicate /accounts/user-info/ calls", async (t) => {
  const stack = backend();
  const userInfoTokens = [];
  t.mock.method(playwrightRequest, "newContext", async () => {
    const base = await stack.open();
    return {
      ...base,
      fetch: async (url, opts) => {
        if (new URL(url).pathname === "/accounts/user-info/") {
          userInfoTokens.push(opts?.headers?.Authorization?.replace(/^Bearer /, ""));
        }
        return base.fetch(url, opts);
      },
    };
  });
  const ownerWithId = async (req, label) => {
    const actor = await stack.owner(req, label);
    return { ...actor, userId: `direct-user-${label}` };
  };
  const scopes = new ScopeActors(PREFIX, ownerWithId);
  t.after(() => scopes.dispose());
  await scopes.provision();
  assert.equal(scopes.ownerA.userId, `direct-user-${PREFIX}-a`);
  assert.equal(scopes.ownerB.userId, `direct-user-${PREFIX}-b`);
  // Only the two invited actors (member, viewer) call /accounts/user-info/.
  assert.equal(userInfoTokens.length, 2);
  assert.ok(userInfoTokens.every((tok) => tok.startsWith("access-uid-")));
});

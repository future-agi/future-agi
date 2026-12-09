import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import {
  catalogOAuthFixture,
  connectorFixtureReport,
  REGISTRATION_HOST,
  catalogOAuthAliasMatches,
  catalogOAuthRequestDelta,
} from "../lib/catalog-oauth-fixture.mjs";
import {
  openMemberBrowserContext,
  signInSecondMember,
  withSecondMemberSession,
} from "../lib/second-member-session.mjs";

const upstream = {
  E2E_STACK: "standalone",
  E2E_GATEWAY_PROFILE: "mcp",
  E2E_MCP_SUBFEATURE_SELECTION: "mcp-upstream",
};

test("only the standalone upstream selection admits the two catalog OAuth variants", () => {
  assert.equal(catalogOAuthFixture(upstream), null);
  for (const trust of ["trusted", "untrusted"]) {
    const env = { ...upstream, E2E_CATALOG_OAUTH_FIXTURE: trust };
    const fixture = catalogOAuthFixture(env);
    assert.equal(fixture.trust, trust);
    assert.equal(
      fixture.sslCertFile,
      trust === "trusted" ? "/opt/e2e/mcp/ca.pem" : "",
    );
    assert.equal(fixture.overlays.length, trust === "trusted" ? 1 : 2);
    const overlays = fixture.overlays.map((path) =>
      readFileSync(new URL(`../../${path}`, import.meta.url), "utf8"),
    );
    assert.match(
      overlays[0],
      new RegExp(REGISTRATION_HOST.replaceAll(".", "\\.")),
    );
    assert.match(overlays[0], /E2E_MCP_MOCK_DISTINCT_REGISTRATION: "1"/);
    if (trust === "untrusted") assert.match(overlays[1], /SSL_CERT_FILE: ""/);
    assert.throws(
      () => catalogOAuthFixture({ ...env, E2E_STACK: "distributed" }),
      /Standalone/,
    );
    assert.throws(
      () =>
        catalogOAuthFixture({ ...env, E2E_MCP_SUBFEATURE_SELECTION: "mcp" }),
      /upstream/,
    );
    assert.throws(
      () => catalogOAuthFixture({ ...env, E2E_GATEWAY_PROFILE: "mcp-signin" }),
      /upstream/,
    );
  }
  assert.throws(
    () =>
      catalogOAuthFixture({
        ...upstream,
        E2E_CATALOG_OAUTH_FIXTURE: "skip-validation",
      }),
    /unrecognized/,
  );
});

test("the extra DNS name belongs only to the declared mock on the internal network", () => {
  const alias = [REGISTRATION_HOST];
  assert.equal(catalogOAuthAliasMatches("mcp-mock", [], alias, true), true);
  assert.equal(catalogOAuthAliasMatches("mcp-mock", [], [], true), false);
  assert.equal(catalogOAuthAliasMatches("mcp-mock", alias, alias, true), false);
  assert.equal(catalogOAuthAliasMatches("app", [], alias, true), false);
  assert.equal(catalogOAuthAliasMatches("mcp-mock", [], alias, false), false);
  assert.equal(catalogOAuthAliasMatches("mcp-mock", [], [], false), true);
});

test("release report keeps managed availability, unit proof and pending real providers separate", () => {
  const report = connectorFixtureReport({
    distinctHosts: true,
    trustedCA: true,
    untrustedCA: true,
    secondMember: true,
  });
  assert.equal(report.releaseCheck, "unverified");
  assert.equal(
    report.fixtures.filter(
      (row) =>
        row.required && row.available && row.evidenceType === "mock-managed",
    ).length,
    3,
  );
  assert.ok(
    report.fixtures
      .filter((row) => row.evidenceType === "real provider")
      .every(
        (row) =>
          !row.required && !row.available && row.coverage === "pending fixture",
      ),
  );
  const missing = connectorFixtureReport({
    distinctHosts: true,
    trustedCA: true,
    secondMember: true,
  });
  assert.equal(missing.releaseCheck, "blocked");
  assert.equal(
    missing.fixtures.find((row) => row.id === "privateCA").coverage,
    "blocked",
  );
});

const scope = { organizationId: "org-id", workspaceId: "ws-id" };
const email = "connector-member@fixture.test";
const password = ["test", "member", "pass"].join("-");
const tokens = { access: "synthetic-access", refresh: "synthetic-refresh" };
const memberInfo = {
  id: "member-id",
  email,
  organization: { id: scope.organizationId },
  org_level: 3,
  ws_level: 3,
  default_workspace_id: scope.workspaceId,
};

function fakeSignIn(info = memberInfo, loginTokens = tokens) {
  const calls = [];
  const authenticated = {
    async get(path) {
      calls.push(["get", path]);
      return info;
    },
  };
  const publicApi = {
    async post(path, data) {
      calls.push(["post", path, data]);
      return loginTokens;
    },
    withAuth(...args) {
      calls.push(["withAuth", ...args]);
      return authenticated;
    },
  };
  return { calls, authenticated, publicApi };
}

test("Member obtains fresh token pair and verifies identity and role in the intended organization", async () => {
  const { calls, authenticated, publicApi } = fakeSignIn();
  const result = await signInSecondMember(publicApi, {
    email,
    password,
    ...scope,
  });
  assert.equal(result.api, authenticated);
  assert.deepEqual(result.tokens, tokens);
  assert.deepEqual(calls, [
    ["post", "/accounts/token/", { email, password, remember_me: true }],
    ["withAuth", tokens, scope.organizationId, scope.workspaceId],
    ["get", "/accounts/user-info/"],
  ]);
  for (const badInfo of [
    { ...memberInfo, org_level: 8 },
    { ...memberInfo, email: "owner@fixture.test" },
    { ...memberInfo, organization: { id: "wrong-org" } },
    { ...memberInfo, ws_level: 8 },
    { ...memberInfo, default_workspace_id: "wrong-workspace" },
  ]) {
    await assert.rejects(
      signInSecondMember(fakeSignIn(badInfo).publicApi, {
        email,
        password,
        ...scope,
      }),
      /Member identity/,
    );
  }
  await assert.rejects(
    signInSecondMember(fakeSignIn(memberInfo, {}).publicApi, {
      email,
      password,
      ...scope,
    }),
    /token pair/,
  );
});

test("second Member gets its own context and page and is disposed even on walk failure", async () => {
  const ownerContext = {};
  const page = {};
  const context = {
    async newPage() {
      return page;
    },
  };
  const browser = {};
  let disposed = 0;
  const member = {
    async browser(received) {
      assert.equal(received, browser);
      return context;
    },
    async dispose() {
      disposed++;
    },
  };
  await assert.rejects(
    withSecondMemberSession(
      browser,
      async () => member,
      async (session) => {
        assert.notEqual(session.context, ownerContext);
        assert.deepEqual(session, { member, context, page });
        throw new Error("walk failed");
      },
    ),
    /walk failed/,
  );
  assert.equal(disposed, 1);
  await assert.rejects(
    withSecondMemberSession(
      browser,
      async () => ({
        ...member,
        async browser() {
          throw new Error("setup failed");
        },
      }),
      async () => {
        assert.fail("missing second context must not run the walk");
      },
    ),
    /setup failed/,
  );
  assert.equal(disposed, 2);
});

const mcpAuthority = "mcp.e2e-public.test:8443";
const registrationAuthority = `${REGISTRATION_HOST}:8443`;
const discovery = {
  method: "GET",
  path: "/.well-known/oauth-protected-resource/mcp",
  authority: mcpAuthority,
  count: 1,
};
const registration = {
  method: "POST",
  path: "/register",
  authority: registrationAuthority,
  count: 1,
};

test("mock request receipts reject unexpected fields and keep per-authority deltas", () => {
  assert.deepEqual(catalogOAuthRequestDelta([], []), []);
  assert.deepEqual(
    catalogOAuthRequestDelta(
      [discovery],
      [{ ...discovery, count: 2 }, registration],
    ),
    [discovery, registration],
  );
  const incorrect = { ...registration, authority: mcpAuthority };
  assert.deepEqual(
    catalogOAuthRequestDelta([registration], [registration, incorrect]),
    [incorrect],
  );
  assert.throws(
    () => catalogOAuthRequestDelta([discovery], []),
    /moved backwards/,
  );
  for (const bad of [
    [{ ...registration, query: "never-export" }],
    [{ ...registration, count: -1 }],
    [registration, registration],
  ]) {
    assert.throws(
      () => catalogOAuthRequestDelta([], bad),
      /invalid mock OAuth request counts/,
    );
  }
});

test("Member browser context starts empty and receives only the Member login and scope", async () => {
  const opts = [];
  const scripts = [];
  const context = {
    async addInitScript(...args) {
      scripts.push(args);
    },
  };
  const browser = {
    async newContext(options) {
      opts.push(options);
      return context;
    },
  };
  const installLogin = () => {};
  const appUrl = "http://localhost:3300";
  assert.equal(
    await openMemberBrowserContext(
      browser,
      appUrl,
      installLogin,
      tokens,
      scope,
    ),
    context,
  );
  assert.deepEqual(opts, [{ baseURL: appUrl }]);
  assert.deepEqual(scripts[0], [
    installLogin,
    { ...tokens, ...scope, origin: appUrl },
  ]);
  assert.deepEqual(scripts[1][1], {
    origin: appUrl,
    organizationId: scope.organizationId,
  });
});

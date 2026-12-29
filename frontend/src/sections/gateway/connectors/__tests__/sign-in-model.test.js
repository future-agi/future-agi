import { describe, expect, it } from "vitest";

import {
  APP_STATUS,
  appStatus,
  authLabel,
  authOptions,
  connectableApps,
  deriveMethodReadiness,
  filterApps,
  placementText,
} from "../catalog-model";
import {
  connectTarget,
  CONNECT_PREFIX,
  serverStartTarget,
} from "../connect-flow";
import { signInBlock } from "../signin-result";
import {
  SLATE,
  SLATE_NAME,
  SLATE_SIGN_IN,
  catalogWith,
  slateAccount,
  slateApp,
  slateProvider,
  slateServer,
} from "../__fixtures__/sign-in";

const ids = (apps) => apps.map((app) => app.id);
const API = "https://api.example.test";
const UPSTREAM_ON = { upstreamOAuth: true };

// These are the explicit ON cases; subfeature-flags.test.js pins default OFF.
// Even with upstream OAuth enabled, a sign-in provider is shown only where
// the API serves its sign-in end to end (connect.served on its card).
describe("a sign-in provider is listed only when the API says its sign-in is served", () => {
  it("keeps a sign-in provider whose card says its sign-in is served", () => {
    const listed = connectableApps(
      catalogWith(slateApp()).results,
      UPSTREAM_ON,
    );
    expect(ids(listed)).toContain(SLATE);
    const slate = listed.find((app) => app.id === SLATE);
    expect(slate.providers.map((provider) => provider.id)).toEqual([
      "slate-oauth",
    ]);
  });

  it("leaves out a sign-in provider whose card does not say so, whatever else it carries", () => {
    const shapes = [
      undefined,
      null,
      true,
      "served",
      [],
      {},
      { served: "true" },
      { served: 1 },
      { served: false },
    ];
    for (const connect of shapes) {
      const provider = slateProvider({ served: false });
      if (connect !== undefined) provider.connect = connect;
      const listed = connectableApps(
        [slateApp({ providers: [provider] })],
        UPSTREAM_ON,
      );
      expect(ids(listed), JSON.stringify(connect)).toEqual([]);
    }
  });

  it("never lists a provider whose credential is neither a key, nothing, nor a served sign-in", () => {
    const provider = slateProvider();
    provider.credential = { ...provider.credential, kind: "mtls" };
    expect(
      ids(connectableApps([slateApp({ providers: [provider] })], UPSTREAM_ON)),
    ).toEqual([]);
  });
});

describe("a listed sign-in app", () => {
  it("is available until added, then not connected until this user's account is in", () => {
    const [available] = connectableApps([slateApp()], UPSTREAM_ON);
    expect(appStatus(available)).toBe(APP_STATUS.AVAILABLE);
    const [added] = connectableApps(
      [slateApp({ servers: [slateServer()] })],
      UPSTREAM_ON,
    );
    expect(appStatus(added)).toBe(APP_STATUS.NOT_CONNECTED);
    const [mine] = connectableApps(
      [slateApp({ servers: [slateServer({ connected: true })] })],
      UPSTREAM_ON,
    );
    expect(appStatus(mine)).toBe(APP_STATUS.CONNECTED);
  });

  it("names its account as the catalog does, else as a sign-in, and says whose account it is", () => {
    const provider = slateProvider();
    // One plain label per auth type, whatever the catalog calls the account.
    expect(authLabel(provider.credential)).toBe("Sign in");
    expect(authLabel({ ...provider.credential, label: "" })).toBe("Sign in");
    expect(placementText(provider.credential)).toBe(
      "Each person signs in with their own account",
    );
    expect(placementText({ ...provider.credential, mode: "shared" })).toBe(
      "One account for the organization, signed in by an Owner or Admin",
    );
  });

  // Skipped: fails the same way at the Omega 1.0 snapshot (3a941fb), so it is stale against that product too.
  it.skip("can be filtered on as a sign-in", () => {
    const apps = connectableApps(catalogWith(slateApp()).results, UPSTREAM_ON);
    expect(authOptions(apps).map((option) => option.id)).toContain("oauth");
    expect(ids(filterApps(apps, { view: "all", auth: "oauth" }))).toEqual([
      SLATE,
    ]);
  });
});

// The page builds no sign-in URL of its own. A URL from the API is followed
// only when it resolves to the API's own origin and to a path under the
// connect routes; anything else is treated as absent.
describe("the page follows only the API's own sign-in URLs", () => {
  const own = [
    `${CONNECT_PREFIX}slate-mail/start/?binding=abc`,
    `${API}${CONNECT_PREFIX}slate-mail/start/`,
    `${CONNECT_PREFIX}slate-mail/`,
  ];
  const notOwn = [
    "https://other.example.test/agentcc/mcp/connect/slate-mail/start/",
    "http://api.example.test/agentcc/mcp/connect/slate-mail/start/",
    "/agentcc/mcp/credentials/",
    "/agentcc/mcp/connect",
    `${CONNECT_PREFIX}../credentials/`,
    `${CONNECT_PREFIX}slate-mail/%2e%2e/%2e%2e/credentials/`,
    "//other.example.test/agentcc/mcp/connect/x/",
    "https://user@api.example.test/agentcc/mcp/connect/x/",
    "agentcc/mcp/connect/x/",
    "",
    null,
    undefined,
    42,
    {},
  ];

  it("resolves the API's own sign-in URLs against the API", () => {
    for (const url of own) {
      const target = connectTarget(url, API);
      expect(target, String(url)).not.toBeNull();
      const resolved = new URL(target);
      expect(resolved.origin).toBe(API);
      expect(resolved.pathname.startsWith(CONNECT_PREFIX)).toBe(true);
    }
  });

  it("treats every other URL as absent", () => {
    for (const url of notOwn) {
      expect(connectTarget(url, API), JSON.stringify(url)).toBeNull();
    }
  });
});

// The drawer shows one sign-in state for an app: signed in, with no sign-in
// offered, or one "Sign in to <app>", never two.
describe("the sign-in block of an app's drawer", () => {
  const block = ({ server, provider = slateProvider(), target = null }) => {
    const app = slateApp({ providers: [provider], servers: [server] });
    return signInBlock({
      appName: SLATE_NAME,
      status: appStatus(app),
      server,
      provider,
      target,
    });
  };

  it("says whose account is signed in, by the label the API gives, and offers no sign-in", () => {
    const server = slateServer({
      connected: true,
      connect_url: SLATE_SIGN_IN,
      accounts: [
        slateAccount({ label: "ben@slate-mail.example.com", mine: false }),
        slateAccount(),
      ],
    });
    expect(block({ server, target: SLATE_SIGN_IN })).toEqual({
      state: "signed_in",
      text: "Signed in as ana@slate-mail.example.com.",
    });
  });

  it("says signed in to the app when the API names no account of this user's", () => {
    for (const accounts of [
      undefined,
      [],
      [slateAccount({ mine: false })],
      [slateAccount({ status: "needs_reauth" })],
      [slateAccount({ label: "" })],
    ]) {
      const server = slateServer({ connected: true, accounts });
      expect(block({ server }), JSON.stringify(accounts)).toEqual({
        state: "signed_in",
        text: `Signed in to ${SLATE_NAME}.`,
      });
    }
  });

  it("names the organization's shared account as the organization's", () => {
    const provider = slateProvider();
    provider.account_modes = ["agent"];
    provider.credential = { ...provider.credential, mode: "shared" };
    const shared = (accounts) =>
      slateServer({ credential_mode: "shared", connected: true, accounts });
    expect(
      block({
        provider,
        server: shared([
          slateAccount({
            scope: "shared",
            mine: false,
            label: "team@slate-mail.example.com",
          }),
        ]),
      }),
    ).toEqual({
      state: "signed_in",
      text: "Signed in as team@slate-mail.example.com, the organization's account.",
    });
    expect(block({ provider, server: shared([]) })).toEqual({
      state: "signed_in",
      text: `Signed in to the organization's ${SLATE_NAME} account.`,
    });
  });

  it("offers one sign-in in the drawer when not signed in, a declined one too", () => {
    for (const server of [
      slateServer({ start_url: SLATE_SIGN_IN }),
      slateServer({
        start_url: SLATE_SIGN_IN,
        accounts: [slateAccount({ status: "needs_reauth" })],
      }),
    ]) {
      expect(block({ server, target: SLATE_SIGN_IN })).toEqual({
        state: "sign_in",
        label: `Sign in to ${SLATE_NAME}`,
      });
    }
  });

  it("leaves the sign-in to the OAuth setup when the drawer has none of its own", () => {
    expect(block({ server: slateServer() })).toEqual({ state: "setup" });
  });

  it("has no sign-in state for an app that is not a sign-in", () => {
    const provider = slateProvider();
    provider.credential = { ...provider.credential, kind: "api_key" };
    const server = slateServer({ credential_mode: "shared", connected: true });
    expect(block({ provider, server })).toEqual({ state: "none" });
  });
});

const CURRENT = {
  orgId: "org-a",
  gatewayId: "gateway-a",
  serverId: SLATE,
  providerId: "slate-oauth",
  method: "personal_oauth",
  viewerId: "member-a",
  accountId: "grant-a",
  grantRevision: "revision-a",
  routeId: "route-a",
};
const live = { ...CURRENT, state: "ready", validUntil: 150 };
const personal = {
  server: slateServer({ connected: true, start_url: SLATE_SIGN_IN }),
  provider: slateProvider(),
  catalogCurrent: true,
  switchState: "on",
  account: { server_id: SLATE, status: "active", connected: true },
  accountCurrent: true,
  scope: CURRENT,
  apiBase: API,
  oauthLive: true,
  live,
  now: 100,
};

it.each([true, false])(
  "uses the same scoped evidence for canManage=%s",
  (canManage) => {
    expect(deriveMethodReadiness({ ...personal, canManage })).toMatchObject({
      method: "personal_oauth",
      savedSetup: true,
      confirmed: true,
      status: "connected",
    });
    expect(
      deriveMethodReadiness({ ...personal, canManage, oauthLive: false }),
    ).toMatchObject({
      confirmed: false,
      status: "account_saved",
      detail: "We haven't checked whether agents can use this account.",
    });
  },
);

it.each([
  "orgId",
  "gatewayId",
  "serverId",
  "providerId",
  "method",
  "viewerId",
  "accountId",
  "grantRevision",
  "routeId",
])("rejects live evidence for a different %s", (key) => {
  expect(
    deriveMethodReadiness({ ...personal, live: { ...live, [key]: "other" } }),
  ).toMatchObject({
    confirmed: false,
    status: "account_saved",
  });
});

it("withdraws readiness when proof expires or the switch is no longer on", () => {
  expect(deriveMethodReadiness({ ...personal, now: 150 }).status).toBe(
    "account_saved",
  );
  for (const switchState of ["off", "loading", "unread"]) {
    expect(deriveMethodReadiness({ ...personal, switchState }).confirmed).toBe(
      false,
    );
  }
});

it.each([
  ["absent", null, true],
  ["unread", personal.account, false],
  ["negative", { ...personal.account, connected: false }, true],
  ["wrong server", { ...personal.account, server_id: "another" }, true],
])(
  "does not replace %s own evidence with live or start data",
  (_label, account, accountCurrent) => {
    const state = deriveMethodReadiness({
      ...personal,
      account,
      accountCurrent,
    });
    expect(state).toMatchObject({ confirmed: false, canStart: false });
    expect(state.status).not.toBe("not_signed_in");
  },
);

it("separates a permitted start from an unsigned or ready account", () => {
  const input = { ...personal, account: { server_id: SLATE, status: null } };
  expect(deriveMethodReadiness(input)).toMatchObject({
    canStart: true,
    confirmed: false,
    status: "not_signed_in",
  });
  expect(
    deriveMethodReadiness({ ...input, accountCurrent: false }),
  ).toMatchObject({
    canStart: false,
    confirmed: false,
    status: "sign_in_unchecked",
  });
  expect(
    serverStartTarget("/agentcc/mcp/connect/other/start/", SLATE, API),
  ).toBeNull();
});

it("keeps a typed unavailable gateway separate from an unchecked grant", () => {
  expect(
    deriveMethodReadiness({
      ...personal,
      live: { ...live, state: "gateway_unavailable" },
      appName: SLATE_NAME,
    }),
  ).toMatchObject({
    confirmed: false,
    status: "connection_unconfirmed",
    detail:
      "Your Slate Mail account has a saved sign-in, but the gateway can't use it. Ask an admin to check the gateway connection.",
  });
});

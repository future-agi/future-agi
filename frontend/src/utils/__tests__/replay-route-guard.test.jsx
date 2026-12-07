import React from "react";
import { act, render } from "@testing-library/react";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  applyReplayRoute,
  deferReplayStart,
  installReplayHistoryGuard,
  installReplayPopStateGuard,
  isCredentialLocation,
  isCredentialPath,
  isCredentialUrl,
  isReplayHeldUrl,
  resetReplayRouteState,
  useReplayRouteGuard,
} from "../replay-route-guard";
import { SIGN_IN_TOKEN_PARAMETERS } from "../saml-telemetry-urls";
import { ONE_TIME_PARAMS, PAGE_PARAMS } from "../analytics-url";

const mocks = vi.hoisted(() => ({ getClient: vi.fn() }));

vi.mock("@sentry/react", () => ({ getClient: mocks.getClient }));

// Synthetic credential path values.
const uid = "TVRJek5EVTI";
const token = "c8x-5f2a1b3c";
const CREDENTIAL_PATHS = [
  `/auth/jwt/verify/${uid}/${token}`,
  `/auth/jwt/invitation/accept/${uid}/${token}`,
  `/auth/jwt/invitation/set-password/${uid}/${token}`,
  `/shared/${token}`,
];

function fakeReplay(mode) {
  const replay = {
    mode,
    getRecordingMode: vi.fn(() => replay.mode),
    stop: vi.fn(() => {
      replay.mode = undefined;
      return Promise.resolve();
    }),
    start: vi.fn(() => {
      replay.mode = "session";
    }),
    startBuffering: vi.fn(() => {
      replay.mode = "buffer";
    }),
  };
  return replay;
}

const calls = (replay) => ({
  stop: replay.stop.mock.calls.length,
  start: replay.start.mock.calls.length,
  startBuffering: replay.startBuffering.mock.calls.length,
});

let navigate;
function Harness() {
  useReplayRouteGuard();
  navigate = useNavigate();
  return null;
}

function mount(replay, path = "/dashboard/develop") {
  mocks.getClient.mockReturnValue({
    getIntegrationByName: (name) => (name === "Replay" ? replay : undefined),
  });
  render(
    <MemoryRouter initialEntries={[path]}>
      <Harness />
    </MemoryRouter>,
  );
}

const go = (path) => act(() => navigate(path));

// Lets stop() promises that have resolved settle, and any restart waiting
// on them run.
const settleStops = () =>
  act(() => new Promise((resolve) => setTimeout(resolve, 0)));

beforeEach(() => {
  vi.clearAllMocks();
  navigate = undefined;
  resetReplayRouteState();
});

// The sign-in link a shared-link page shows to a visitor who is not signed in
// (returnTo holds the page, token included), and the same page passed in the
// other return parameters.
const LOGIN_RETURN_URLS = [
  `/auth/jwt/login?returnTo=%2Fshared%2F${token}`,
  `/auth/jwt/login?next=%2Fshared%2F${token}`,
  `/auth/jwt/login?redirect=%2Fshared%2F${token}`,
];

// SSO and OAuth landings: each sign-in token parameter in the query and in
// the fragment (synthetic value).
const signInToken = "sgn-7d41c0e9b2";
const SIGN_IN_PARAMETERS = [
  "sso_token",
  "access_token",
  "refresh_token",
  "id_token",
  "onboarding_token",
  "onboarding_gcp_token",
  // Any onboarding_* name.
  "onboarding_azure_token",
  "saml_code",
  "oauth_code",
];
const SIGN_IN_URLS = SIGN_IN_PARAMETERS.flatMap((name) => [
  `/auth/jwt/login?${name}=${signInToken}&next=%2Fdashboard`,
  `/auth/jwt/login#${name}=${signInToken}&token_type=bearer`,
]);
// Landings the backend builds: OAuth sign-in without auth=saml (the SAML
// bootstrap does not strip these), and marketplace sign-up.
const LANDING_URLS = [
  `/dashboard/develop?sso_token=${signInToken}&is_new_user=false`,
  `/?sso_token=${signInToken}&is_new_user=true&next=%2Fdashboard%2Fdevelop`,
  `/auth/jwt/register?onboarding_token=${signInToken}`,
  `/auth/jwt/register?onboarding_gcp_token=${signInToken}`,
];
// Names secret on one page only: the support sign-in page's session tokens,
// the MCP authorization request, and the connector callbacks.
const ROUTE_SIGN_IN_URLS = [
  `/sos?access=${signInToken}&refresh=${signInToken}`,
  `/sos#access=${signInToken}`,
  `/SOS/?refresh=${signInToken}`,
  `/mcp/authorize?request_id=${signInToken}&client_id=app`,
  `/mcp/authorize/?code=${signInToken}`,
  `/mcp/oauth/authorize?state=${signInToken}`,
  `/integrations/slack/callback/?code=${signInToken}`,
  `/falcon-ai/mcp-connectors/c-1/oauth/callback/?state=${signInToken}`,
  // The GitHub App install return (integrations/views/github.py).
  `/dashboard/settings/integrations?github=complete&state=${signInToken}&setup_action=install&code=${signInToken}&installation_id=42`,
  `/dashboard/settings/integrations?github=complete&state=${signInToken}`,
];

describe("credential page detection", () => {
  it.each(CREDENTIAL_PATHS)("treats %s as a credential page", (path) => {
    expect(isCredentialPath(path)).toBe(true);
  });

  it.each([
    "/dashboard/develop",
    "/auth/jwt/login",
    "/auth/jwt/verify",
    "/shared",
    "/dashboard/shared/abc",
  ])("treats %s as an ordinary page", (path) => {
    expect(isCredentialPath(path)).toBe(false);
  });

  it.each([
    ...LOGIN_RETURN_URLS,
    `/auth/jwt/login?returnTo=/shared/${token}`,
    `/auth/jwt/login?keep=1&RETURNTO=%2Fshared%2F${token}`,
    // A full page URL, encoded once and twice.
    `/auth/jwt/login?returnTo=https%3A%2F%2Fapp.owned.invalid%2Fshared%2F${token}`,
    `/auth/jwt/login?next=https%253A%252F%252Fapp.owned.invalid%252Fshared%252F${token}`,
    // A path encoded four times.
    `/auth/jwt/login?redirect=%2525252Fshared%2525252F${token}`,
    // A return parameter nested in another one, and in a hash route.
    `/auth/jwt/login?returnTo=%2Fauth%2Fjwt%2Flogin%3Fnext%3Dhttps%253A%252F%252Fapp.owned.invalid%252Fshared%252F${token}`,
    `/#/auth/jwt/login?next=https%3A%2F%2Fapp.owned.invalid%2Fshared%2F${token}`,
    `/auth/jwt/login#next=https%3A%2F%2Fapp.owned.invalid%2Fauth%2Fjwt%2Fverify%2F${uid}%2F${token}`,
  ])("treats %s as a credential URL", (url) => {
    expect(isCredentialUrl(url)).toBe(true);
  });

  it.each([
    "/auth/jwt/login?returnTo=%2Fdashboard%2Fdevelop",
    "/auth/jwt/login?next=https%3A%2F%2Fapp.owned.invalid%2Fshared",
    "/auth/jwt/login?redirect=%2Fdashboard%3Fq%3D100%2525",
    "/auth/jwt/login?returnTo=100%",
    "/dashboard/develop?tab=shared#section",
  ])("treats %s as an ordinary URL", (url) => {
    expect(isCredentialUrl(url)).toBe(false);
  });

  it.each([...SIGN_IN_URLS, ...LANDING_URLS, ...ROUTE_SIGN_IN_URLS])(
    "treats the sign-in landing %s as a credential URL",
    (url) => {
      expect(isCredentialUrl(url)).toBe(true);
    },
  );

  describe("limits (a URL past a limit counts as a credential URL)", () => {
    // "A" percent-encoded n times: "%41", "%2541", "%252541", ...
    const encodedTimes = (n) => `%${"25".repeat(n - 1)}41`;

    it("decoding: a value still encoded after four decoding steps", () => {
      // Four steps decode "A" encoded four times completely: ordinary.
      expect(isCredentialUrl(`/auth/jwt/login?next=${encodedTimes(4)}`)).toBe(
        false,
      );
      // Encoded five times it is still encoded after four steps.
      expect(isCredentialUrl(`/auth/jwt/login?next=${encodedTimes(5)}`)).toBe(
        true,
      );
    });

    it("nesting: return parameters nested more than four deep", () => {
      expect(
        isCredentialUrl("/a?next=/b?next=/c?next=/d?next=/e"),
      ).toBe(false);
      expect(
        isCredentialUrl("/a?next=/b?next=/c?next=/d?next=/e?next=/f"),
      ).toBe(true);
    });

    it("budget: more than 64 values classified", () => {
      const query = (count) =>
        Array.from({ length: count }, (_, index) => `next=/p${index}`).join(
          "&",
        );
      expect(isCredentialUrl(`/a?${query(60)}`)).toBe(false);
      expect(isCredentialUrl(`/a?${query(70)}`)).toBe(true);
    });
  });

  it.each([
    // A sign-in token parameter inside a return parameter, encoded once.
    `/auth/jwt/login?next=%2Fdashboard%3Fsso_token%3D${signInToken}`,
    // Encoded parameter name.
    `/auth/jwt/login?%73so_token=${signInToken}`,
    `/auth/jwt/login?ID_TOKEN=${signInToken}`,
    // A hash route with its own query.
    `/#/auth/jwt/login?access_token=${signInToken}`,
    // The one-time code and token on a sign-in callback path.
    `/saml2_auth/complete/?code=${signInToken}`,
    `/backend/saml2_auth/acs/#token=${signInToken}`,
    // A route hyphen percent-encoded once, twice and three times.
    `/auth/jwt/invitation/set%2Dpassword/${uid}/${token}`,
    `/auth/jwt/invitation/set%252dpassword/${uid}/${token}`,
    `/auth/jwt/invitation/set%25252Dpassword/${uid}/${token}`,
    `/auth/jwt/login?returnTo=%2Fauth%2Fjwt%2Finvitation%2Fset%252Dpassword%2F${uid}%2F${token}`,
    // The MCP authorization request in the sign-in link AuthGuard builds,
    // and in the continue and redirect_uri return parameters.
    `/auth/jwt/login?returnTo=%2Fmcp%2Fauthorize%3Frequest_id%3D${signInToken}`,
    `/auth/jwt/login?continue=%2Fmcp%2Fauthorize%3Frequest_id%3D${signInToken}`,
    `/auth/jwt/login?redirect_uri=%2Fmcp%2Fauthorize%3Fstate%3D${signInToken}`,
    // MCP OAuth routes under a path prefix.
    `/api/mcp/oauth/authorize/?state=${signInToken}`,
    `/backend/v1/mcp/oauth/approve-info/?request_id=${signInToken}`,
  ])("treats %s as a credential URL", (url) => {
    expect(isCredentialUrl(url)).toBe(true);
  });

  it.each([
    // code and token are ordinary parameter names elsewhere.
    "/dashboard/develop?code=python",
    "/dashboard/develop?token=usage",
    "/dashboard/develop?tab=tokens#token_count=4",
    "/auth/jwt/login?sso_token_hint=1",
    // access and refresh are secret on the support sign-in page only.
    "/dashboard/settings?access=admin&refresh=30",
    "/sos/help?access=admin",
    "/sos",
    // request_id, code and state are ordinary off the pages that read them.
    "/dashboard/gateway/logs?request_id=req-1",
    "/dashboard/develop?code=python&state=open",
    "/dashboard/settings/callback?code=python&state=open",
    "/auth/jwt/register?onboarding=1",
    "/mcp/authorize-help?request_id=req-1",
    "/auth/jwt/login?continue=%2Fdashboard&redirect_uri=%2Fdashboard%2Fdevelop",
    // The integrations page without the GitHub install values.
    "/dashboard/settings/integrations?github=connected&installation_id=42",
    "/dashboard/settings/integrations?return_to=%2Fdashboard&platform=slack",
  ])("treats %s as an ordinary URL", (url) => {
    expect(isCredentialUrl(url)).toBe(false);
  });

  it("names the sign-in token parameters in one list shared with analytics", () => {
    expect(SIGN_IN_TOKEN_PARAMETERS.anyPage).toEqual(
      expect.arrayContaining([
        "sso_token",
        "access_token",
        "refresh_token",
        "id_token",
        "onboarding_token",
        "onboarding_gcp_token",
        "saml_code",
        "oauth_code",
      ]),
    );
    expect(SIGN_IN_TOKEN_PARAMETERS.anyPage).toEqual([...ONE_TIME_PARAMS]);
    expect(SIGN_IN_TOKEN_PARAMETERS.anyPagePrefixes).toEqual(["onboarding_"]);
    expect(SIGN_IN_TOKEN_PARAMETERS.ssoCallback).toEqual(
      expect.arrayContaining(["c", "code", "state", "token"]),
    );
    const routes = Object.fromEntries(
      SIGN_IN_TOKEN_PARAMETERS.routes.map(({ id, params }) => [id, params]),
    );
    expect(routes).toEqual({
      "support-sign-in": ["access", "refresh"],
      "mcp-authorization": ["request_id", "code", "state"],
      "connector-callback": ["code", "state", "c"],
      "github-install-handoff": ["code", "state"],
    });
    // The same entries the analytics address cleaning uses.
    for (const entry of SIGN_IN_TOKEN_PARAMETERS.routes) {
      expect(PAGE_PARAMS).toContain(entry);
    }
  });

  it("classifies a location from its path, query and fragment", () => {
    expect(
      isCredentialLocation({
        pathname: "/auth/jwt/login",
        search: `?returnTo=%2Fshared%2F${token}`,
        hash: "",
      }),
    ).toBe(true);
    expect(
      isCredentialLocation({
        pathname: "/auth/jwt/login",
        search: "",
        hash: `#next=%2Fshared%2F${token}`,
      }),
    ).toBe(true);
    expect(
      isCredentialLocation({ pathname: "/auth/jwt/login", search: "", hash: "" }),
    ).toBe(false);
  });

  it("counts an address with a user name or password as a credential location, read from the parsed href", () => {
    // A browser Location has href but no username or password fields (only
    // URL objects do): the stubs carry href alone, as window.location does.
    expect(
      isCredentialLocation({ href: "https://user:pass@app.example.test/dashboard" }),
    ).toBe(true);
    expect(
      isCredentialLocation({ href: "https://user@app.example.test/dashboard" }),
    ).toBe(true);
    expect(
      isCredentialLocation({ href: "https://:pass@app.example.test/dashboard" }),
    ).toBe(true);
    expect(
      isCredentialLocation({ href: "https://app.example.test/dashboard" }),
    ).toBe(false);
    // With the router-style fields as well, the href still decides.
    expect(
      isCredentialLocation({
        href: "https://user:pass@app.example.test/dashboard",
        pathname: "/dashboard",
        search: "",
        hash: "",
      }),
    ).toBe(true);
    // An "@" in the path or query is not a user name.
    expect(
      isCredentialLocation({
        href: "https://app.example.test/members/a@example.test?owner=b@example.test",
      }),
    ).toBe(false);
  });

  it("reads the path, query and fragment of an href-only location", () => {
    expect(
      isCredentialLocation({
        href: `https://app.example.test/auth/jwt/login?returnTo=%2Fshared%2F${token}`,
      }),
    ).toBe(true);
    expect(
      isCredentialLocation({
        href: "https://app.example.test/dashboard/skills?search=quarterly",
      }),
    ).toBe(true);
  });
});

// Product decision: the Skills page keeps ?search= in the
// address. Replay's Meta event writes window.location.href outside every
// hook, so Replay is held while a PAGE_FREE_TEXT_QUERY_KEYS name is in the
// query (also in the fragment, or inside a return parameter) and resumes
// when it is gone, like on a credential URL.
const SEARCH_URLS = [
  "/dashboard/skills?search=quarterly%20report",
  "/dashboard/skills?tag=x&search=https%3A%2F%2Ffiles.example.test%2Fp%3Fsig%3Ds",
  "/dashboard/skills#section?search=quarterly",
  `/auth/jwt/login?${new URLSearchParams({ returnTo: "/dashboard/skills?search=quarterly" })}`,
];

describe("Replay held while free text is in the query", () => {
  it.each(SEARCH_URLS)("holds Replay on %s", (url) => {
    expect(isReplayHeldUrl(url)).toBe(true);
    // Not a credential URL: telemetry keeps the rest of the address.
    expect(isCredentialUrl(url)).toBe(false);
  });

  it.each(["/dashboard/skills", "/dashboard/skills?tag=search", "/dashboard/search"])(
    "does not hold Replay on %s",
    (url) => {
      expect(isReplayHeldUrl(url)).toBe(false);
    },
  );

  it("start check: the real window.location on a search page holds the start", () => {
    const historyMethods = Object.getPrototypeOf(window.history);
    const setUrl = (url) =>
      historyMethods.replaceState.call(window.history, null, "", url);
    try {
      setUrl("/dashboard/skills?search=quarterly");
      // main.jsx AfterFirstPaint: isCredentialLocation(window.location).
      expect(isCredentialLocation(window.location)).toBe(true);
      setUrl("/dashboard/skills");
      expect(isCredentialLocation(window.location)).toBe(false);
    } finally {
      setUrl("/");
    }
  });

  it.each(SEARCH_URLS)(
    "route guard: stops Replay on a move to %s and restarts it when the search is gone",
    async (url) => {
      const replay = fakeReplay("session");
      mount(replay);
      go(url);
      expect(calls(replay)).toEqual({ stop: 1, start: 0, startBuffering: 0 });
      go("/dashboard/skills");
      await settleStops();
      expect(calls(replay)).toEqual({ stop: 1, start: 1, startBuffering: 0 });
    },
  );

  it("route guard: a search typed on the page (only the query changes) stops Replay", () => {
    const replay = fakeReplay("buffer");
    mount(replay, "/dashboard/skills?tag=x");
    go("/dashboard/skills?tag=x&search=q");
    expect(calls(replay)).toEqual({ stop: 1, start: 0, startBuffering: 0 });
  });

  it("a start deferred on a search page runs once the search is cleared", () => {
    const start = vi.fn();
    mount(undefined, "/dashboard/skills?search=quarterly");
    deferReplayStart(start);
    go("/dashboard/skills?search=quarterly%20q3");
    expect(start).not.toHaveBeenCalled();
    go("/dashboard/skills");
    expect(start).toHaveBeenCalledOnce();
  });

  it("history guard: pushState to a search URL stops Replay before the URL changes", () => {
    const historyMethods = Object.getPrototypeOf(window.history);
    const setUrl = (url) =>
      historyMethods.replaceState.call(window.history, null, "", url);
    setUrl("/dashboard/skills");
    const uninstall = installReplayHistoryGuard(window);
    try {
      const replay = fakeReplay("session");
      const seen = [];
      replay.stop.mockImplementation(() => {
        seen.push(window.location.pathname + window.location.search);
        replay.mode = undefined;
        return Promise.resolve();
      });
      mocks.getClient.mockReturnValue({
        getIntegrationByName: (name) =>
          name === "Replay" ? replay : undefined,
      });
      window.history.pushState(null, "", "/dashboard/skills?search=q");
      expect(seen).toEqual(["/dashboard/skills"]);
      expect(window.location.search).toBe("?search=q");
    } finally {
      uninstall();
      setUrl("/");
    }
  });
});

// A page opened from a link Replay blocks (replay-block.js) because a query
// value holds another URL: its own address holds that URL, encoded, and
// Replay's Meta event would write it as it is. Synthetic signature.
const signedFile = encodeURIComponent(
  "https://files.example.test/report.pdf?sv=1&sig=s1g4c9",
);
const URL_VALUE_URLS = [
  `/dashboard?file=${signedFile}`,
  `/dashboard?tab=2&${signedFile}`,
  `/dashboard#/viewer/${signedFile}?x=1`,
  `/dashboard?traceFilter=${encodeURIComponent(JSON.stringify({ u: "https://files.example.test/p?sig=s1g4c9" }))}`,
];

describe("Replay held while a query value holds another URL", () => {
  it.each(URL_VALUE_URLS)("holds Replay on %s", (url) => {
    expect(isReplayHeldUrl(url)).toBe(true);
    // Not a credential URL: telemetry keeps the rest of the address.
    expect(isCredentialUrl(url)).toBe(false);
  });

  it.each([
    "/dashboard?tab=2",
    "/auth/jwt/login?next=%2Fdashboard",
    "/dashboard?file=report%20q3.pdf",
    `/dashboard?next=${encodeURIComponent(`${window.location.origin}/dashboard/develop`)}`,
  ])("does not hold Replay on %s", (url) => {
    expect(isReplayHeldUrl(url)).toBe(false);
  });

  it("start check: the real window.location with such a value holds the start", () => {
    const historyMethods = Object.getPrototypeOf(window.history);
    const setUrl = (url) =>
      historyMethods.replaceState.call(window.history, null, "", url);
    try {
      setUrl(`/dashboard?file=${signedFile}`);
      expect(isCredentialLocation(window.location)).toBe(true);
      setUrl("/dashboard");
      expect(isCredentialLocation(window.location)).toBe(false);
    } finally {
      setUrl("/");
    }
  });

  it.each(URL_VALUE_URLS)(
    "route guard: stops Replay on a move to %s and restarts it when the value is gone",
    async (url) => {
      const replay = fakeReplay("session");
      mount(replay);
      go(url);
      expect(calls(replay)).toEqual({ stop: 1, start: 0, startBuffering: 0 });
      go("/dashboard");
      await settleStops();
      expect(calls(replay)).toEqual({ stop: 1, start: 1, startBuffering: 0 });
    },
  );

  it("a start deferred on such a page runs once the value is gone", () => {
    const start = vi.fn();
    mount(undefined, `/dashboard?file=${signedFile}`);
    deferReplayStart(start);
    go(`/dashboard?file=${signedFile}&tab=2`);
    expect(start).not.toHaveBeenCalled();
    go("/dashboard?tab=2");
    expect(start).toHaveBeenCalledOnce();
  });

  it("history guard: pushState to such a URL stops Replay before the URL changes", () => {
    const historyMethods = Object.getPrototypeOf(window.history);
    const setUrl = (url) =>
      historyMethods.replaceState.call(window.history, null, "", url);
    setUrl("/dashboard");
    const uninstall = installReplayHistoryGuard(window);
    try {
      const replay = fakeReplay("session");
      const seen = [];
      replay.stop.mockImplementation(() => {
        seen.push(window.location.pathname + window.location.search);
        replay.mode = undefined;
        return Promise.resolve();
      });
      mocks.getClient.mockReturnValue({
        getIntegrationByName: (name) =>
          name === "Replay" ? replay : undefined,
      });
      window.history.pushState(null, "", `/dashboard?file=${signedFile}`);
      expect(seen).toEqual(["/dashboard"]);
      expect(window.location.search).toBe(`?file=${signedFile}`);
    } finally {
      uninstall();
      setUrl("/");
    }
  });
});

describe("Replay while the app moves between pages", () => {
  it.each(CREDENTIAL_PATHS)(
    "stops Replay once on entering %s",
    (path) => {
      const replay = fakeReplay("session");
      mount(replay);
      go(path);
      expect(replay.stop).toHaveBeenCalledOnce();
      expect(calls(replay)).toEqual({ stop: 1, start: 0, startBuffering: 0 });
    },
  );

  it("stops during the commit, before any effect that runs after paint", () => {
    // Probe sits before the guard, so its passive effect runs first; Replay
    // is already stopped there only if the guard acted in the commit.
    const replay = fakeReplay("buffer");
    const seen = [];
    function Probe() {
      const { pathname } = useLocation();
      React.useEffect(() => {
        seen.push([pathname, replay.stop.mock.calls.length]);
      }, [pathname]);
      return null;
    }
    mocks.getClient.mockReturnValue({
      getIntegrationByName: (name) => (name === "Replay" ? replay : undefined),
    });
    render(
      <MemoryRouter initialEntries={["/dashboard/develop"]}>
        <Probe />
        <Harness />
      </MemoryRouter>,
    );
    go(`/shared/${token}`);
    expect(seen).toEqual([
      ["/dashboard/develop", 0],
      [`/shared/${token}`, 1],
    ]);
  });

  it.each([
    ["session", "start"],
    ["buffer", "startBuffering"],
  ])("restarts a %s recording with %s on leaving", async (mode, method) => {
    const replay = fakeReplay(mode);
    mount(replay);
    go(`/shared/${token}`);
    go(`/shared/${token}/traces/t-1`);
    expect(replay.stop).toHaveBeenCalledOnce();
    expect(replay.start).not.toHaveBeenCalled();
    expect(replay.startBuffering).not.toHaveBeenCalled();
    go("/dashboard/develop");
    // After the stop() promise settles.
    await settleStops();
    expect(replay[method]).toHaveBeenCalledOnce();
    expect(calls(replay)).toEqual({
      stop: 1,
      start: method === "start" ? 1 : 0,
      startBuffering: method === "startBuffering" ? 1 : 0,
    });
  });

  it("does not start Replay on leaving if it was not recording", () => {
    const replay = fakeReplay(undefined);
    mount(replay);
    go(`/auth/jwt/verify/${uid}/${token}`);
    go("/auth/jwt/login");
    expect(calls(replay)).toEqual({ stop: 0, start: 0, startBuffering: 0 });
  });

  it("does nothing after landing on a credential page where Replay never started", () => {
    const replay = fakeReplay(undefined);
    mount(replay, `/shared/${token}`);
    go("/dashboard/develop");
    expect(calls(replay)).toEqual({ stop: 0, start: 0, startBuffering: 0 });
  });

  it("makes no calls between two ordinary pages", () => {
    const replay = fakeReplay("session");
    mount(replay);
    go("/dashboard/observe");
    go("/auth/jwt/login");
    expect(calls(replay)).toEqual({ stop: 0, start: 0, startBuffering: 0 });
    expect(replay.getRecordingMode).not.toHaveBeenCalled();
  });

  it("does nothing without a Replay integration", () => {
    mocks.getClient.mockReturnValue(undefined);
    render(
      <MemoryRouter initialEntries={["/dashboard/develop"]}>
        <Harness />
      </MemoryRouter>,
    );
    expect(() => go(`/shared/${token}`)).not.toThrow();
    expect(() => go("/dashboard/develop")).not.toThrow();
  });

  it.each(LOGIN_RETURN_URLS)(
    "stops Replay on a move to the sign-in page %s",
    async (url) => {
      const replay = fakeReplay("session");
      mount(replay);
      go(url);
      expect(calls(replay)).toEqual({ stop: 1, start: 0, startBuffering: 0 });
      go("/dashboard/develop");
      await settleStops();
      expect(calls(replay)).toEqual({ stop: 1, start: 1, startBuffering: 0 });
    },
  );

  it.each([...SIGN_IN_URLS, ...LANDING_URLS, ...ROUTE_SIGN_IN_URLS])(
    "stops Replay on a move to the sign-in landing %s",
    async (url) => {
      const replay = fakeReplay("session");
      mount(replay);
      go(url);
      expect(calls(replay)).toEqual({ stop: 1, start: 0, startBuffering: 0 });
      go("/dashboard/develop");
      await settleStops();
      expect(calls(replay)).toEqual({ stop: 1, start: 1, startBuffering: 0 });
    },
  );

  it("stops Replay when only the query changes to a credential URL", () => {
    const replay = fakeReplay("buffer");
    mount(replay, "/auth/jwt/login?returnTo=%2Fdashboard%2Fdevelop");
    go(`/auth/jwt/login?returnTo=%2Fshared%2F${token}`);
    expect(calls(replay)).toEqual({ stop: 1, start: 0, startBuffering: 0 });
  });

  it("stops Replay when only the fragment changes to a credential URL", () => {
    const replay = fakeReplay("session");
    mount(replay, "/auth/jwt/login");
    go(`/auth/jwt/login#next=%2Fshared%2F${token}`);
    expect(calls(replay)).toEqual({ stop: 1, start: 0, startBuffering: 0 });
  });
});

describe("Replay start deferred from a credential page", () => {
  it("runs once, on the first move to an ordinary page", () => {
    const start = vi.fn();
    mount(undefined, `/auth/jwt/login?returnTo=%2Fshared%2F${token}`);
    deferReplayStart(start);
    go(`/shared/${token}`);
    expect(start).not.toHaveBeenCalled();
    go("/dashboard/develop");
    expect(start).toHaveBeenCalledOnce();
    go("/dashboard/observe");
    go(`/shared/${token}`);
    go("/dashboard/develop");
    expect(start).toHaveBeenCalledOnce();
  });

  it("is cleared by passing undefined", () => {
    const start = vi.fn();
    mount(undefined, `/shared/${token}`);
    deferReplayStart(start);
    deferReplayStart(undefined);
    go("/dashboard/develop");
    expect(start).not.toHaveBeenCalled();
  });

  it("runs once the integrations page has removed the GitHub install values", () => {
    const start = vi.fn();
    const landing = `/dashboard/settings/integrations?github=complete&state=${signInToken}&setup_action=install&code=${signInToken}&installation_id=42`;
    expect(isCredentialUrl(landing)).toBe(true);
    mount(undefined, landing);
    deferReplayStart(start);
    expect(start).not.toHaveBeenCalled();
    // IntegrationsList.jsx: navigate(location.pathname, { replace: true }).
    act(() => navigate("/dashboard/settings/integrations", { replace: true }));
    expect(start).toHaveBeenCalledOnce();
  });
});

describe("Replay restarted while its stop() is still pending", () => {
  // Models stop() in @sentry-internal/replay 9.28.1: recording ends at once;
  // when the final flush finishes, stop() destroys the event buffer the
  // integration holds at that moment (which a start() made in between
  // replaced) and clears the session, and then its promise resolves.
  function slowStopReplay(mode) {
    const replay = fakeReplay(mode);
    const pending = [];
    replay.buffer = { from: "initial" };
    replay.stop.mockImplementation(() => {
      replay.mode = undefined;
      return new Promise((resolve) => pending.push(resolve));
    });
    replay.start.mockImplementation(() => {
      replay.mode = "session";
      replay.buffer = { from: "start" };
    });
    replay.startBuffering.mockImplementation(() => {
      replay.mode = "buffer";
      replay.buffer = { from: "startBuffering" };
    });
    const finishStop = () =>
      act(async () => {
        replay.buffer = null;
        replay.session = undefined;
        pending.shift()();
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
    return { replay, finishStop };
  }

  const historyMethods = Object.getPrototypeOf(window.history);
  // Moves the jsdom URL without the router.
  const setUrl = (url) =>
    historyMethods.replaceState.call(window.history, null, "", url);

  afterEach(() => setUrl("/"));

  it.each([
    ["session", "start"],
    ["buffer", "startBuffering"],
  ])(
    "a %s recording restarts with %s only after stop() settles, and keeps recording",
    async (mode, method) => {
      const { replay, finishStop } = slowStopReplay(mode);
      mount(replay);
      go(`/shared/${token}`);
      go("/dashboard/develop");
      expect(calls(replay)).toEqual({ stop: 1, start: 0, startBuffering: 0 });
      await finishStop();
      expect(replay[method]).toHaveBeenCalledOnce();
      expect(replay.buffer).toEqual({ from: method });
    },
  );

  it("does not restart when the app moves to a credential URL again before stop() settles", async () => {
    const { replay, finishStop } = slowStopReplay("session");
    mount(replay);
    go(`/shared/${token}`);
    go("/dashboard/develop");
    go(`/auth/jwt/verify/${uid}/${token}`);
    await finishStop();
    expect(calls(replay)).toEqual({ stop: 1, start: 0, startBuffering: 0 });
    // The next ordinary page restarts it, with no stop pending.
    go("/dashboard/develop");
    expect(calls(replay)).toEqual({ stop: 1, start: 1, startBuffering: 0 });
    expect(replay.buffer).toEqual({ from: "start" });
  });

  it("restarts once for several ordinary pages shown while stop() is pending", async () => {
    const { replay, finishStop } = slowStopReplay("session");
    mount(replay);
    go(`/shared/${token}`);
    go("/dashboard/develop");
    go("/dashboard/observe");
    go("/dashboard/develop?tab=2");
    await finishStop();
    expect(calls(replay)).toEqual({ stop: 1, start: 1, startBuffering: 0 });
    expect(replay.buffer).toEqual({ from: "start" });
  });

  it("does not restart when the address shows a credential URL as stop() settles", async () => {
    const { replay, finishStop } = slowStopReplay("session");
    mount(replay);
    go(`/shared/${token}`);
    go("/dashboard/develop");
    setUrl(`/auth/jwt/login?returnTo=%2Fshared%2F${token}`);
    await finishStop();
    expect(calls(replay)).toEqual({ stop: 1, start: 0, startBuffering: 0 });
    setUrl("/dashboard/observe");
    go("/dashboard/observe");
    expect(calls(replay)).toEqual({ stop: 1, start: 1, startBuffering: 0 });
  });

  // The settle check uses the whole held-URL rule (isReplayHeldUrl), not
  // only the credential classifier.
  it.each([
    "/dashboard/skills?search=quarterly",
    `/dashboard?file=${signedFile}`,
  ])(
    "does not restart when the address shows %s as stop() settles",
    async (url) => {
      const { replay, finishStop } = slowStopReplay("session");
      mount(replay);
      go(`/shared/${token}`);
      go("/dashboard/develop");
      setUrl(url);
      await finishStop();
      expect(calls(replay)).toEqual({ stop: 1, start: 0, startBuffering: 0 });
      setUrl("/dashboard/observe");
      go("/dashboard/observe");
      expect(calls(replay)).toEqual({ stop: 1, start: 1, startBuffering: 0 });
    },
  );
});

describe("Replay stopped before the History API changes the URL", () => {
  let uninstall;
  const historyMethods = Object.getPrototypeOf(window.history);

  // Moves the jsdom URL without passing through the installed hooks.
  const setUrl = (url) =>
    historyMethods.replaceState.call(window.history, null, "", url);

  function useReplay(replay) {
    mocks.getClient.mockReturnValue({
      getIntegrationByName: (name) => (name === "Replay" ? replay : undefined),
    });
  }

  let uninstallPopState;

  beforeEach(() => {
    setUrl("/dashboard/develop");
    uninstallPopState = installReplayPopStateGuard(window);
    uninstall = installReplayHistoryGuard(window);
  });

  afterEach(() => {
    uninstall();
    uninstallPopState();
    setUrl("/");
  });

  it("wraps outside a wrapper installed earlier, so stop() runs before that wrapper's handlers", () => {
    uninstall();
    const order = [];
    // Shape of Sentry's history wrapper: handlers get the target URL, then
    // the wrapped method runs.
    const inner = window.history.pushState;
    window.history.pushState = function sdkWrapper(...args) {
      order.push(["sdk handler", String(args[2])]);
      return inner.apply(this, args);
    };
    try {
      uninstall = installReplayHistoryGuard(window);
      const replay = fakeReplay("session");
      replay.stop.mockImplementation(() => {
        order.push(["stop", window.location.pathname]);
        return Promise.resolve();
      });
      useReplay(replay);
      window.history.pushState(null, "", `/shared/${token}`);
      expect(order).toEqual([
        ["stop", "/dashboard/develop"],
        ["sdk handler", `/shared/${token}`],
      ]);
      expect(window.location.pathname).toBe(`/shared/${token}`);
    } finally {
      uninstall();
      window.history.pushState = inner;
      uninstall = installReplayHistoryGuard(window);
    }
  });

  it.each(["pushState", "replaceState"])(
    "%s to a credential URL calls stop() while the old URL is still current",
    (method) => {
      const replay = fakeReplay("session");
      const seen = [];
      replay.stop.mockImplementation(() => {
        seen.push(window.location.pathname + window.location.search);
        replay.mode = undefined;
        return Promise.resolve();
      });
      useReplay(replay);
      window.history[method](
        null,
        "",
        `/auth/jwt/login?returnTo=%2Fshared%2F${token}`,
      );
      expect(seen).toEqual(["/dashboard/develop"]);
      expect(window.location.search).toBe(`?returnTo=%2Fshared%2F${token}`);
      expect(calls(replay)).toEqual({ stop: 1, start: 0, startBuffering: 0 });
    },
  );

  it.each([...SIGN_IN_URLS, ...LANDING_URLS])(
    "replaceState to the sign-in landing %s calls stop() while the old URL is current",
    (url) => {
      const replay = fakeReplay("buffer");
      const seen = [];
      replay.stop.mockImplementation(() => {
        seen.push(window.location.pathname + window.location.hash);
        replay.mode = undefined;
        return Promise.resolve();
      });
      useReplay(replay);
      window.history.replaceState(null, "", url);
      expect(seen).toEqual(["/dashboard/develop"]);
      expect(calls(replay)).toEqual({ stop: 1, start: 0, startBuffering: 0 });
    },
  );

  it("pushState to an absolute credential URL calls stop() first", () => {
    const replay = fakeReplay("buffer");
    const order = [];
    replay.stop.mockImplementation(() => {
      order.push(["stop", window.location.pathname]);
      return Promise.resolve();
    });
    useReplay(replay);
    window.history.pushState(
      null,
      "",
      `${window.location.origin}/shared/${token}`,
    );
    order.push(["after", window.location.pathname]);
    expect(order).toEqual([
      ["stop", "/dashboard/develop"],
      ["after", `/shared/${token}`],
    ]);
  });

  it("leaves ordinary moves, and calls without a URL, alone", () => {
    const replay = fakeReplay("session");
    useReplay(replay);
    window.history.pushState(null, "", "/dashboard/observe");
    window.history.replaceState({ idx: 1 }, "");
    window.history.pushState(null, "", "/auth/jwt/login?next=%2Fdashboard");
    expect(calls(replay)).toEqual({ stop: 0, start: 0, startBuffering: 0 });
    expect(window.location.pathname).toBe("/auth/jwt/login");
  });

  it("popstate into a credential URL calls stop() before later popstate listeners run", () => {
    const replay = fakeReplay("session");
    useReplay(replay);
    const order = [];
    replay.stop.mockImplementation(() => {
      order.push("stop");
      replay.mode = undefined;
      return Promise.resolve();
    });
    // Stands for the handlers Sentry, Replay and the router register later.
    const later = () => order.push("later listener");
    window.addEventListener("popstate", later);
    try {
      setUrl(`/shared/${token}`);
      window.dispatchEvent(new PopStateEvent("popstate", { state: null }));
    } finally {
      window.removeEventListener("popstate", later);
    }
    expect(order).toEqual(["stop", "later listener"]);
  });

  it("shares the stopped mode with the route guard, which restarts on leaving", async () => {
    const replay = fakeReplay("buffer");
    useReplay(replay);
    window.history.pushState(null, "", `/shared/${token}`);
    expect(calls(replay)).toEqual({ stop: 1, start: 0, startBuffering: 0 });
    // The stop settles while the credential page is shown.
    await settleStops();
    mount(replay, `/shared/${token}`);
    expect(calls(replay)).toEqual({ stop: 1, start: 0, startBuffering: 0 });
    go("/dashboard/develop");
    expect(calls(replay)).toEqual({ stop: 1, start: 0, startBuffering: 1 });
  });

  it("does not break navigation when Replay throws", () => {
    const replay = fakeReplay("session");
    replay.stop.mockImplementation(() => {
      throw new Error("unavailable");
    });
    useReplay(replay);
    expect(() =>
      window.history.pushState(null, "", `/shared/${token}`),
    ).not.toThrow();
    expect(window.location.pathname).toBe(`/shared/${token}`);
  });

  it("installs once per window and restores the original methods", () => {
    const wrapped = window.history.pushState;
    expect(wrapped).not.toBe(historyMethods.pushState);
    installReplayHistoryGuard(window)();
    expect(window.history.pushState).toBe(wrapped);
    uninstall();
    expect(window.history.pushState).toBe(historyMethods.pushState);
    expect(window.history.replaceState).toBe(historyMethods.replaceState);
    uninstall = installReplayHistoryGuard(window);
    expect(window.history.pushState).not.toBe(historyMethods.pushState);
  });

  it("removes the popstate listener", () => {
    const replay = fakeReplay("session");
    useReplay(replay);
    // A second install is a no-op; removing it keeps the first listener.
    installReplayPopStateGuard(window)();
    uninstallPopState();
    setUrl(`/shared/${token}`);
    window.dispatchEvent(new PopStateEvent("popstate", { state: null }));
    expect(replay.stop).not.toHaveBeenCalled();
    uninstallPopState = installReplayPopStateGuard(window);
    window.dispatchEvent(new PopStateEvent("popstate", { state: null }));
    expect(replay.stop).toHaveBeenCalledOnce();
  });
});

describe("applyReplayRoute", () => {
  it("records the mode at stop time and clears it after restarting", async () => {
    const replay = fakeReplay("buffer");
    const state = { stoppedMode: undefined };
    applyReplayRoute(state, `/shared/${token}`, replay);
    expect(state.stoppedMode).toBe("buffer");
    applyReplayRoute(state, "/dashboard/develop", replay);
    // The restart waits for the stop() promise.
    expect(calls(replay)).toEqual({ stop: 1, start: 0, startBuffering: 0 });
    await settleStops();
    expect(state.stoppedMode).toBeUndefined();
    expect(calls(replay)).toEqual({ stop: 1, start: 0, startBuffering: 1 });
  });

  it("restarts at once when stop() returns no promise", () => {
    const replay = fakeReplay("session");
    replay.stop.mockImplementation(() => {
      replay.mode = undefined;
    });
    const state = { stoppedMode: undefined };
    applyReplayRoute(state, `/shared/${token}`, replay);
    applyReplayRoute(state, "/dashboard/develop", replay);
    expect(calls(replay)).toEqual({ stop: 1, start: 1, startBuffering: 0 });
  });

  it("stops without restarting when the recording mode cannot be read", () => {
    const replay = fakeReplay("buffer");
    delete replay.getRecordingMode;
    const state = { stoppedMode: undefined };
    applyReplayRoute(state, `/shared/${token}`, replay);
    applyReplayRoute(state, "/dashboard/develop", replay);
    expect(calls(replay)).toEqual({ stop: 1, start: 0, startBuffering: 0 });
  });
});

/* eslint-disable react/prop-types */
import {
  afterAll,
  afterEach,
  beforeAll,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { Link } from "react-router-dom";

const LOGIN = "/auth/jwt/login";
const REGISTER = "/auth/jwt/register";
const PROJECTS = "/dashboard/projects";
const INSIGHTS = "/dashboard/insights/p1/ask";
const PAGES = [LOGIN, REGISTER, PROJECTS, INSIGHTS];

const mocks = vi.hoisted(() => ({
  renderRoot: vi.fn(),
  noteSentryReplayPath: vi.fn(),
  syncPostHogReplay: vi.fn(),
  applyReplayRouteRule: vi.fn(),
}));

// main.jsx renders into #root as it loads. Its element is captured here and
// rendered by the tests; every other container gets a real root.
vi.mock("react-dom/client", async (importOriginal) => {
  const actual = await importOriginal();
  const createRoot = (container, options) =>
    container?.id === "root"
      ? { render: mocks.renderRoot }
      : actual.createRoot(container, options);
  return {
    ...actual,
    createRoot,
    default: { ...actual.default, createRoot },
  };
});

// The page tree is replaced by links, so a click navigates through the router
// that main.jsx mounts.
vi.mock("src/app", () => ({
  default: function AppStub() {
    return (
      <nav>
        {PAGES.map((page) => (
          <Link key={page} to={page}>
            {page}
          </Link>
        ))}
      </nav>
    );
  },
}));

// The three calls ReplayRoute makes for each path.
vi.mock("src/utils/saml-telemetry-urls", async (importOriginal) => ({
  ...(await importOriginal()),
  noteSentryReplayPath: mocks.noteSentryReplayPath,
}));
vi.mock("src/utils/PostHog", () => ({
  initPostHog: vi.fn(),
  syncPostHogReplay: mocks.syncPostHogReplay,
}));
vi.mock("src/utils/sentry-replay-routes", () => ({
  applyReplayRouteRule: mocks.applyReplayRouteRule,
}));

// No Sentry client, so AfterFirstPaint never applies the route rule itself.
vi.mock("@sentry/react", () => ({
  init: vi.fn(),
  getClient: () => undefined,
  addIntegration: vi.fn(),
  makeFetchTransport: vi.fn(),
  reactRouterV6BrowserTracingIntegration: vi.fn(),
}));

// Startup work that reaches the network, the document or global prototypes.
vi.mock("src/config-global", async (importOriginal) => ({
  ...(await importOriginal()),
  CURRENT_ENVIRONMENT: "local",
  RUNTIME_CONFIG_MISSING: false,
}));
vi.mock("react-google-recaptcha-v3", () => ({
  GoogleReCaptchaProvider: function GoogleReCaptchaProvider({ children }) {
    return children;
  },
}));
vi.mock("src/components/loading-screen", () => ({
  SplashScreen: function SplashScreen() {
    return null;
  },
}));
vi.mock("src/components/runtime-config-missing", () => ({
  default: function RuntimeConfigMissing() {
    return null;
  },
}));
vi.mock("src/auth/saml-bootstrap", () => ({ bootstrapSamlSession: vi.fn() }));
vi.mock("src/auth/aws-marketplace-link", () => ({
  captureAwsMarketplaceLinkCode: vi.fn(),
}));
vi.mock("src/sections/omega/shell/flags", () => ({
  settleOmegaConsoleSwitch: vi.fn(),
}));
vi.mock("src/utils/translationDomGuard", () => ({
  applyTranslationDomGuard: vi.fn(),
}));
vi.mock("src/utils/localMonaco", () => ({ configureLocalMonaco: vi.fn() }));
vi.mock("src/utils/chunkRecovery", () => ({ importWithRecovery: vi.fn() }));
vi.mock("src/utils/popBeforeRouter", () => ({}));
vi.mock("src/components/charts/apex-defaults", () => ({}));
vi.mock("src/assets/fonts/fonts.css", () => ({}));

function expectReplaySyncedWith(paths) {
  const calls = paths.map((path) => [path]);
  expect(mocks.noteSentryReplayPath.mock.calls).toEqual(calls);
  expect(mocks.syncPostHogReplay.mock.calls).toEqual(calls);
  expect(mocks.applyReplayRouteRule.mock.calls).toEqual(calls);
}

describe("ReplayRoute in the tree main.jsx renders", () => {
  let rootEl = null;
  let tree;

  // One load serves every test. BrowserRouter reads the address when it mounts,
  // so each render of the element starts on the page open at that moment.
  beforeAll(async () => {
    rootEl = document.createElement("div");
    rootEl.id = "root";
    document.body.appendChild(rootEl);
    await import("src/main.jsx");
    expect(mocks.renderRoot).toHaveBeenCalledOnce();
    tree = mocks.renderRoot.mock.calls[0][0];
  });

  afterEach(() => {
    cleanup();
    window.history.replaceState(null, "", "/");
    vi.clearAllMocks();
  });

  afterAll(() => {
    rootEl?.remove();
    rootEl = null;
  });

  it.each([
    ["an auth page", [LOGIN, PROJECTS, REGISTER, INSIGHTS]],
    ["a dashboard page", [PROJECTS, LOGIN, INSIGHTS, PROJECTS]],
  ])("syncs replay with each path, starting on %s", (_, paths) => {
    const [first, ...rest] = paths;
    window.history.replaceState(null, "", first);
    render(tree);
    expectReplaySyncedWith([first]);

    rest.forEach((path, index) => {
      fireEvent.click(screen.getByRole("link", { name: path }));
      expect(window.location.pathname).toBe(path);
      expectReplaySyncedWith(paths.slice(0, index + 2));
    });
  });
});

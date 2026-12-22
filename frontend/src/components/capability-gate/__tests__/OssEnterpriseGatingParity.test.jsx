import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, renderHook, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  MemoryRouter,
  Outlet,
  Route,
  Routes,
  useLocation,
} from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { palette } from "src/theme/palette";

const capabilities = vi.hoisted(() => ({
  features: {},
  metrics_enabled: false,
}));
const authState = vi.hoisted(() => ({
  user: { organization_role: "Owner", ws_enabled: false },
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("@iconify/react", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, Icon: () => null };
});
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => authState,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-1",
    currentWorkspaceRole: "workspace_admin",
  }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({
    mode: "oss",
    isOSS: true,
    isCloud: false,
    isEE: false,
    isLoading: false,
    isSuccess: true,
  }),
  usePostLoginPath: () => "/dashboard/get-started",
}));
vi.mock("src/api/hostUpdates/host-update-status", () => ({
  useHostUpdateAccess: () => ({ allowed: false }),
}));
vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({ data: [] }),
  useWorkspaceFromList: vi.fn(),
}));
vi.mock("src/auth/guard", async (importOriginal) => {
  const actual = await importOriginal();
  const pass = ({ children }) => children ?? <Outlet />;
  return Object.fromEntries(Object.keys(actual).map((name) => [name, pass]));
});
vi.mock("src/layouts/dashboard", () => ({
  default: ({ children }) => children ?? <Outlet />,
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: (url) =>
        url.endsWith("/api/capabilities/")
          ? Promise.resolve({ data: { ...capabilities } })
          : Promise.reject(new Error(`unexpected ${url}`)),
    },
  };
});

import CapabilityGate, { EnterpriseMark } from "../index";
import { CAPABILITY, CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";
import {
  OPENS_AI_GATEWAY,
  useNavData,
  useNavSettingsData,
} from "src/layouts/dashboard/config-navigation";
import { dashboardRoutes } from "src/routes/sections/dashboard";
import Router from "src/routes/sections/index";
import SecurityConfigTab from "src/sections/gateway/settings/SecurityConfigTab";
import GuardrailConfigTab from "src/sections/gateway/settings/GuardrailConfigTab";
import AuditConfigTab from "src/sections/gateway/settings/AuditConfigTab";

const OSS_LOCKED_IDS = [
  CAPABILITY.ERROR_FEED,
  CAPABILITY.FALCON_AI,
  CAPABILITY.TURING_MODELS,
  CAPABILITY.PROTECT,
  CAPABILITY.INSTANT_EVAL,
  CAPABILITY.INSIGHTS,
  CAPABILITY.FIX_MY_AGENT,
  CAPABILITY.AUDIT_LOGS,
  CAPABILITY.SCIM,
  CAPABILITY.PROJECT_RBAC,
  CAPABILITY.CUSTOM_ROLES,
  CAPABILITY.DATA_MASKING,
  CAPABILITY.EXTENDED_RETENTION,
  CAPABILITY.CUSTOM_BRAND,
  CAPABILITY.DEDICATED_SUPPORT,
];

function makeCapabilities(allowed, reasonCode = "LICENSE_MISSING") {
  const features = {};
  for (const id of OSS_LOCKED_IDS) {
    features[id] = allowed
      ? { allowed: true, reason_code: null }
      : { allowed: false, reason_code: reasonCode };
  }
  return { features, metrics_enabled: false };
}

function makeWrapper(seedCaps) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  if (seedCaps) {
    client.setQueryData(CAPABILITIES_QUERY_KEY, { data: seedCaps });
  }
  const Wrapper = ({ children }) => (
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <ThemeProvider theme={createTheme({ palette: palette("light") })}>
          <MemoryRouter>{children}</MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>
  );
  Wrapper.propTypes = { children: PropTypes.node };
  return { Wrapper, client };
}

beforeEach(() => {
  const ossCaps = makeCapabilities(false, "LICENSE_MISSING");
  capabilities.features = ossCaps.features;
  capabilities.metrics_enabled = false;
  authState.user = { organization_role: "Owner", ws_enabled: false };
});

afterEach(() => {
  cleanup();
});

describe("Community OSS vs Enterprise CapabilityGate parity", () => {
  it.each([
    [CAPABILITY.ERROR_FEED, "Error Feed is not available on this deployment"],
    [CAPABILITY.FALCON_AI, "Chat is not available on this deployment"],
    [CAPABILITY.INSTANT_EVAL, "Upgrade to use Instant eval"],
    [CAPABILITY.INSIGHTS, "Upgrade to use Insights"],
    [CAPABILITY.FIX_MY_AGENT, "Upgrade to use Epoch"],
    [CAPABILITY.DATA_MASKING, "Upgrade to use Privacy & Data Masking"],
    [CAPABILITY.PROTECT, "Upgrade to use Protect Guardrails"],
  ])(
    "renders the canonical OSSUpgradeGate card for %s in Community OSS",
    async (featureId, expectedTitle) => {
      const { Wrapper } = makeWrapper(
        makeCapabilities(false, "LICENSE_MISSING"),
      );
      render(
        <Wrapper>
          <CapabilityGate feature={featureId}>
            <div>Secret Enterprise Content</div>
          </CapabilityGate>
        </Wrapper>,
      );

      expect(await screen.findByText(expectedTitle)).toBeInTheDocument();
      expect(screen.queryByText("Secret Enterprise Content")).toBeNull();
    },
  );

  it.each(OSS_LOCKED_IDS)(
    "unlocks %s cleanly when an active Enterprise license grants it",
    async (featureId) => {
      const { Wrapper } = makeWrapper(makeCapabilities(true));
      render(
        <Wrapper>
          <CapabilityGate feature={featureId}>
            <div>Unlocked Enterprise Content</div>
          </CapabilityGate>
        </Wrapper>,
      );

      expect(
        await screen.findByText("Unlocked Enterprise Content"),
      ).toBeInTheDocument();
    },
  );

  it("wraps every Enterprise route in dashboardRoutes with CapabilityGate", () => {
    const [dashboard] = dashboardRoutes(
      { organization_role: "Owner", ws_enabled: false },
      null,
      { isCloud: false },
    );

    const findByPath = (nodes, path) => nodes.find((n) => n.path === path);

    const errorFeed = findByPath(dashboard.children, "error-feed");
    for (const child of errorFeed.children) {
      expect(child.element.type).toBe(CapabilityGate);
      expect(child.element.props.feature).toBe(CAPABILITY.ERROR_FEED);
    }

    const simulate = findByPath(dashboard.children, "simulate");
    const improvements = findByPath(simulate.children, "improvements");
    expect(improvements.element.type).toBe(CapabilityGate);
    expect(improvements.element.props.feature).toBe(CAPABILITY.FIX_MY_AGENT);

    const envWorkspace = findByPath(simulate.children, "environments/:envId");
    const envImprovement = findByPath(
      envWorkspace.children,
      "improvements/:fixId",
    );
    expect(envImprovement.element.type).toBe(CapabilityGate);
    expect(envImprovement.element.props.feature).toBe(CAPABILITY.FIX_MY_AGENT);

    const agents = findByPath(dashboard.children, "agents");
    const connected = findByPath(agents.children, "connected/:agentId");
    for (const tab of ["epochs", "constraints"]) {
      const route = findByPath(connected.children, tab);
      expect(route.element.type).toBe(CapabilityGate);
      expect(route.element.props.feature).toBe(CAPABILITY.FIX_MY_AGENT);
    }
  });
});

describe("Sidebar EnterpriseMark indicators in OSS vs Enterprise", () => {
  it("marks Error Feed and Chat with EnterpriseMark in OSS mode", () => {
    const { Wrapper } = makeWrapper(makeCapabilities(false, "LICENSE_MISSING"));
    const nav = renderHook(() => useNavData(), { wrapper: Wrapper }).result
      .current;
    const settingsNav = renderHook(() => useNavSettingsData(), {
      wrapper: Wrapper,
    }).result.current;

    const allNav = nav.flatMap((section) => section.items);
    const errorFeed = allNav.find((item) => item.title === "Error Feed");
    const chat = allNav.find((item) => item.title === "Chat");
    const tracing = allNav.find((item) => item.title === "Tracing");

    expect(errorFeed?.info?.type).toBe(EnterpriseMark);
    expect(chat?.info?.type).toBe(EnterpriseMark);
    expect(tracing?.info).toBeUndefined();

    // Settings → Connectors redirects to AI Gateway Connectors, which is not
    // an Enterprise page: it carries the AI Gateway cue, not EnterpriseMark.
    const allSettings = settingsNav.flatMap((section) => section.items);
    const connectors = allSettings.find((item) => item.title === "Connectors");
    expect(connectors?.info).toBe(OPENS_AI_GATEWAY);
  });

  it("removes EnterpriseMark from Error Feed and Chat when licensed", () => {
    const { Wrapper } = makeWrapper(makeCapabilities(true));
    const nav = renderHook(() => useNavData(), { wrapper: Wrapper }).result
      .current;
    const settingsNav = renderHook(() => useNavSettingsData(), {
      wrapper: Wrapper,
    }).result.current;

    const allNav = nav.flatMap((section) => section.items);
    expect(allNav.find((i) => i.title === "Error Feed")?.info).toBeUndefined();
    expect(allNav.find((i) => i.title === "Chat")?.info).toBeUndefined();

    const allSettings = settingsNav.flatMap((section) => section.items);
    expect(allSettings.find((i) => i.title === "Connectors")?.info).toBe(
      OPENS_AI_GATEWAY,
    );
  });
});

describe("Gateway Enterprise controls (Data Masking & Protect) in OSS vs Enterprise", () => {
  it("gates Privacy & PII Redaction in OSS and unlocks it with EE license", () => {
    const oss = makeWrapper(makeCapabilities(false, "LICENSE_MISSING"));
    const { unmount } = render(
      <oss.Wrapper>
        <SecurityConfigTab
          ipAcl={{}}
          privacy={{ enabled: false }}
          toolPolicy={{}}
          onIpAclChange={() => {}}
          onPrivacyChange={() => {}}
          onToolPolicyChange={() => {}}
        />
      </oss.Wrapper>,
    );

    expect(
      screen.getByText(
        /Privacy & PII redaction requires an Enterprise license/,
      ),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Enable privacy mode")).toBeDisabled();
    unmount();

    const ee = makeWrapper(makeCapabilities(true));
    render(
      <ee.Wrapper>
        <SecurityConfigTab
          ipAcl={{}}
          privacy={{ enabled: false }}
          toolPolicy={{}}
          onIpAclChange={() => {}}
          onPrivacyChange={() => {}}
          onToolPolicyChange={() => {}}
        />
      </ee.Wrapper>,
    );
    expect(
      screen.queryByText(
        /Privacy & PII redaction requires an Enterprise license/,
      ),
    ).toBeNull();
    expect(screen.getByLabelText("Enable privacy mode")).not.toBeDisabled();
  });

  it("marks Future AGI Protect guardrail as Enterprise in OSS while keeping BYOK guardrails unlocked", () => {
    const oss = makeWrapper(makeCapabilities(false, "LICENSE_MISSING"));
    render(
      <oss.Wrapper>
        <GuardrailConfigTab guardrails={{ checks: {} }} onChange={() => {}} />
      </oss.Wrapper>,
    );

    expect(screen.getByText("Future AGI Eval")).toBeInTheDocument();
    expect(screen.getByText("Enterprise")).toBeInTheDocument();
    expect(screen.getByText("Llama Guard")).toBeInTheDocument();
  });

  it("gates AuditConfigTab export controls in OSS and unlocks them when licensed", () => {
    const oss = makeWrapper(makeCapabilities(false, "LICENSE_MISSING"));
    render(
      <oss.Wrapper>
        <AuditConfigTab
          audit={{ enabled: false, sinks: [] }}
          onChange={() => {}}
        />
      </oss.Wrapper>,
    );

    expect(screen.getByText("Audit logging")).toBeInTheDocument();
    expect(screen.getByText("Enterprise")).toBeInTheDocument();
    expect(
      screen.getByText(/Audit log export sinks require Future AGI Enterprise/i),
    ).toBeInTheDocument();
    expect(screen.getByRole("checkbox")).toBeDisabled();

    cleanup();

    const ee = makeWrapper(makeCapabilities(true));
    render(
      <ee.Wrapper>
        <AuditConfigTab
          audit={{ enabled: false, sinks: [] }}
          onChange={() => {}}
        />
      </ee.Wrapper>,
    );

    expect(screen.getByRole("checkbox")).not.toBeDisabled();
    expect(
      screen.queryByText(
        /Audit log export sinks require Future AGI Enterprise/i,
      ),
    ).not.toBeInTheDocument();
  });
});

describe("Root /console alias redirect", () => {
  it("redirects /console and /console/runs/1?tab=logs to /dashboard/console", async () => {
    function CaptureLocation() {
      const loc = useLocation();
      return (
        <div data-testid="loc">{`${loc.pathname}${loc.search}${loc.hash}`}</div>
      );
    }

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <HelmetProvider>
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={["/console/runs/1?tab=logs"]}>
            <Routes>
              <Route
                path="/dashboard/console/*"
                element={<CaptureLocation />}
              />
              <Route path="*" element={<Router />} />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>
      </HelmetProvider>,
    );

    expect(await screen.findByTestId("loc")).toHaveTextContent(
      "/dashboard/console/runs/1?tab=logs",
    );
  });
});

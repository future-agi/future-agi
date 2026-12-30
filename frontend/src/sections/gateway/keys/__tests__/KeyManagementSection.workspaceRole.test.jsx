/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import KeyManagementSection from "../KeyManagementSection";
import { GATEWAY_VIEWER_KEY_REASON } from "../../constants/gatewayAdmin";

const state = vi.hoisted(() => ({
  orgLevel: 3,
  orgReady: true,
  wsRole: "workspace_member",
  wsReady: true,
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "user-1" } }),
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: state.orgLevel,
    currentOrganizationId: "org-1",
    isReady: state.orgReady,
  }),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "workspace-1",
    currentWorkspaceRole: state.wsRole,
    // As the server sends it: never below the organization level.
    wsLevel: Math.max(state.orgLevel ?? 0, 3),
    isReady: state.wsReady,
  }),
}));

vi.mock("src/sections/settings/BillingV2/useCentralBilling", () => ({
  useCentralBilling: () => ({
    credits: null,
    creditsAvailable: false,
    visible: false,
    isLoading: false,
  }),
}));

vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1" }),
}));

vi.mock("../hooks/useApiKeys", () => ({
  useApiKeys: () => ({
    data: [
      {
        id: "k1",
        name: "prod key",
        status: "active",
        owner: "Owner",
        user: "owner-user",
        organization: "org-1",
        allowedModels: [],
        allowedProviders: [],
      },
    ],
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
  useCreateApiKey: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateApiKey: () => ({ mutate: vi.fn(), isPending: false }),
  useRotateApiKey: () => ({ mutate: vi.fn(), isPending: false }),
  useSyncApiKeys: () => ({ mutate: vi.fn(), isPending: false }),
  useRevokeApiKey: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../../guardrails/hooks/useGuardrailPolicies", () => ({
  useGuardrailPolicies: () => ({ data: [] }),
  policiesForKey: () => [],
}));

vi.mock("../CreateKeyDialog", () => ({
  default: ({ open }) =>
    open ? <div role="dialog" aria-label="Create API key" /> : null,
}));
vi.mock("../KeyDetailDrawer", () => ({ default: () => null }));

const PAGE = "/dashboard/gateway/keys";
const CREATE_LINK = `${PAGE}?create=1`;
const theme = createTheme();

function Where() {
  const location = useLocation();
  return <div data-testid="where">{location.pathname + location.search}</div>;
}

function renderPage(path = PAGE) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const page = () => (
    <QueryClientProvider client={client}>
      <HelmetProvider>
        <MemoryRouter initialEntries={[path]}>
          <ThemeProvider theme={theme}>
            <KeyManagementSection />
            <Where />
          </ThemeProvider>
        </MemoryRouter>
      </HelmetProvider>
    </QueryClientProvider>
  );
  const view = render(page());
  return { refresh: () => view.rerender(page()) };
}

const createButton = () => screen.getByRole("button", { name: "Create key" });
const createDialog = () =>
  screen.queryByRole("dialog", { name: "Create API key" });
const reason = () => screen.queryByTestId("gateway-keys-viewer-reason");
const address = () => screen.getByTestId("where").textContent;

// The page waits: no dialog, no reason, and the create link is still there.
function expectHeldLink() {
  expect(createButton()).toBeDisabled();
  expect(createDialog()).toBeNull();
  expect(reason()).toBeNull();
  expect(address()).toBe(CREATE_LINK);
}

// The page refused: it says why and drops the create link.
async function expectRefusedLink() {
  expect(createButton()).toBeDisabled();
  expect(createDialog()).toBeNull();
  expect(reason()).toHaveTextContent(GATEWAY_VIEWER_KEY_REASON);
  await waitFor(() => expect(address()).toBe(PAGE));
  expect(createDialog()).toBeNull();
}

function expectOpenLink() {
  expect(createDialog()).toBeInTheDocument();
  expect(address()).toBe(CREATE_LINK);
}

const READ_ONLY_ROLES = [
  "workspace_viewer",
  "workspace_operator",
  "Viewer",
  "Operator",
  "not_a_role",
];

describe("Create key and the workspace role of a Member", () => {
  beforeEach(() => {
    state.orgLevel = 3;
    state.orgReady = true;
    state.wsRole = "workspace_member";
    state.wsReady = true;
  });

  it.each(READ_ONLY_ROLES)("is disabled for %s and says why", (role) => {
    state.wsRole = role;
    renderPage();
    expect(createButton()).toBeDisabled();
    expect(reason()).toHaveTextContent(GATEWAY_VIEWER_KEY_REASON);
  });

  it.each(READ_ONLY_ROLES)("refuses the create link for %s", async (role) => {
    state.wsRole = role;
    renderPage(CREATE_LINK);
    await expectRefusedLink();
  });

  it.each([
    ["a workspace Member", 3, "workspace_member"],
    ["a workspace Admin", 3, "workspace_admin"],
    ["an organization Admin", 8, "workspace_viewer"],
  ])("lets %s create a key", async (_, orgLevel, role) => {
    const user = userEvent.setup();
    state.orgLevel = orgLevel;
    state.wsRole = role;
    renderPage();
    expect(createButton()).toBeEnabled();
    expect(reason()).toBeNull();
    expect(createDialog()).toBeNull();
    await user.click(createButton());
    expect(createDialog()).toBeInTheDocument();
  });

  it.each(["workspace_member", "workspace_admin"])(
    "opens the dialog from the create link for %s",
    (role) => {
      state.wsRole = role;
      renderPage(CREATE_LINK);
      expectOpenLink();
    },
  );

  it("holds the create link until the organization is ready", () => {
    state.orgReady = false;
    const page = renderPage(CREATE_LINK);
    expectHeldLink();

    state.orgReady = true;
    page.refresh();
    expectOpenLink();
  });

  it("opens the held link when a ready organization gets its level", () => {
    state.orgLevel = null;
    const page = renderPage(CREATE_LINK);
    expectHeldLink();

    state.orgLevel = 3;
    page.refresh();
    expectOpenLink();
  });

  it("refuses the held link when the level is too low", async () => {
    state.orgLevel = null;
    const page = renderPage(CREATE_LINK);
    expectHeldLink();

    state.orgLevel = 1;
    page.refresh();
    await expectRefusedLink();
  });

  it.each([null, "workspace_viewer", "workspace_member"])(
    "holds the link while the workspace loads with the role %s",
    (role) => {
      state.wsRole = role;
      state.wsReady = false;
      const page = renderPage(CREATE_LINK);
      expectHeldLink();

      state.wsRole = "workspace_member";
      state.wsReady = true;
      page.refresh();
      expectOpenLink();
    },
  );

  it.each([null, "workspace_viewer", "workspace_member"])(
    "refuses the link held with the role %s when it is read-only",
    async (role) => {
      state.wsRole = role;
      state.wsReady = false;
      const page = renderPage(CREATE_LINK);
      expectHeldLink();

      state.wsRole = "workspace_viewer";
      state.wsReady = true;
      page.refresh();
      await expectRefusedLink();
    },
  );

  it("does not open for a Member without a workspace", async () => {
    state.wsRole = null;
    renderPage(CREATE_LINK);
    expect(createButton()).toBeDisabled();
    expect(createDialog()).toBeNull();
    await waitFor(() => expect(address()).toBe(PAGE));
  });

  it.each([
    ["the button", PAGE],
    ["the create link", CREATE_LINK],
  ])("keeps a dialog from %s open during a new check", async (_, path) => {
    const user = userEvent.setup();
    const page = renderPage(path);
    if (path === PAGE) await user.click(createButton());
    const dialog = createDialog();
    expect(dialog).toBeInTheDocument();

    state.wsReady = false;
    page.refresh();
    expect(createDialog()).toBe(dialog);

    state.wsReady = true;
    page.refresh();
    expect(createDialog()).toBe(dialog);
  });

  it("closes an open dialog when the new check finds a Viewer", async () => {
    const page = renderPage(CREATE_LINK);
    expectOpenLink();

    state.wsReady = false;
    page.refresh();
    expect(createDialog()).toBeInTheDocument();

    state.wsRole = "workspace_viewer";
    state.wsReady = true;
    page.refresh();
    await expectRefusedLink();
  });
});

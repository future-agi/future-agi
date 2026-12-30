/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import GatewaySnippetKey from "./GatewaySnippetKey";
import { GATEWAY_VIEWER_KEY_REASON } from "../constants/gatewayAdmin";

const state = vi.hoisted(() => ({
  organization: "org-a",
  orgLevel: 3,
  orgReady: true,
  wsRole: "workspace_member",
  wsReady: true,
  result: { secret: "synthetic-new-key", allowedModels: [], allowedProviders: [] },
}));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ user: { id: "user-a" } }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationId: state.organization,
    orgLevel: state.orgLevel,
    isReady: state.orgReady,
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "workspace-a",
    currentWorkspaceRole: state.wsRole,
    // As the server sends it: never below the organization level.
    wsLevel: Math.max(state.orgLevel ?? 0, 3),
    isReady: state.wsReady,
  }),
}));
vi.mock("../keys/CreateKeyDialog", () => ({
  default: ({ onCreated, onClose }) => (
    <button onClick={() => { onCreated(state.result); onClose(); }}>Finish creation</button>
  ),
}));

async function createKey(user) {
  await user.click(screen.getByRole("button", { name: "Create a key" }));
  await user.click(screen.getByRole("button", { name: "Finish creation" }));
}

describe("Overview inline key", () => {
  beforeEach(() => {
    state.result = { secret: "synthetic-new-key", allowedModels: [], allowedProviders: [] };
    state.organization = "org-a";
    state.orgLevel = 3;
    state.orgReady = true;
    state.wsRole = "workspace_member";
    state.wsReady = true;
  });

  it.each([
    { allowedModels: ["gpt-4.1"] },
    { allowedProviders: ["groq"] },
    { requestedModels: ["groq/chat"] },
    { requestedProviders: ["groq"] },
    { allowedModels: "malformed" },
  ])("R3-KEYS-ONBOARDING-03 withholds a known-denied request for %j", async (restrictions) => {
    const user = userEvent.setup();
    state.result = { ...state.result, ...restrictions };
    render(<GatewaySnippetKey gatewayId="default" route={{ id: "openai/gpt-4.1", provider: "openai" }}>
      {(secret) => <pre data-testid="request">{secret}</pre>}
    </GatewaySnippetKey>);
    await createKey(user);
    expect(screen.queryByTestId("request")).toBeNull();
    expect(screen.getByText(/does not match this key/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy key" })).toBeEnabled();
  });

  it("R3-KEYS-ONBOARDING-03 rechecks the selected route and still permits model discovery", async () => {
    const user = userEvent.setup();
    state.result = { ...state.result, allowedModels: ["openai/gpt-4.1"], allowedProviders: ["openai"] };
    const view = (route) => <GatewaySnippetKey gatewayId="default" route={route}>
      {(secret) => <pre data-testid="request">{secret}</pre>}
    </GatewaySnippetKey>;
    const { rerender } = render(view({ id: "openai/gpt-4.1", provider: "openai" }));
    await createKey(user);
    expect(screen.getByTestId("request")).toHaveTextContent("synthetic-new-key");
    rerender(view({ id: "groq/chat", provider: "groq" }));
    expect(screen.queryByTestId("request")).toBeNull();
    rerender(view(null));
    expect(screen.getByTestId("request")).toHaveTextContent("synthetic-new-key");
  });
  it("R3-KEYS-ONBOARDING-01 reveals and copies a key even with no request recipe", async () => {
    const user = userEvent.setup();
    render(<GatewaySnippetKey gatewayId="default">{() => null}</GatewaySnippetKey>);
    await createKey(user);
    expect(screen.getByText("synthetic-new-key")).toBeInTheDocument();
    expect(screen.getByText(/only time.*secret/i)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Copy key" }));
    expect(await navigator.clipboard.readText()).toBe("synthetic-new-key");
    await user.click(screen.getByRole("button", { name: "Forget key" }));
    expect(screen.queryByText("synthetic-new-key")).toBeNull();
    expect(screen.queryByRole("button", { name: "Copy key" })).toBeNull();
  });

  it("R3-KEYS-ONBOARDING-01 forgets the secret when organization scope changes", async () => {
    const user = userEvent.setup();
    const view = <GatewaySnippetKey gatewayId="default">{() => null}</GatewaySnippetKey>;
    const { rerender } = render(view);
    await createKey(user);
    state.organization = "org-b";
    rerender(<GatewaySnippetKey gatewayId="default">{() => null}</GatewaySnippetKey>);
    expect(screen.queryByText("synthetic-new-key")).toBeNull();
    state.organization = "org-a";
  });

  const snippet = () => (
    <GatewaySnippetKey gatewayId="default">
      {() => <pre data-testid="request">curl example</pre>}
    </GatewaySnippetKey>
  );
  const renderSnippet = () => render(snippet());

  it.each([
    ["an organization Viewer", { orgLevel: 1, wsRole: "workspace_viewer" }],
    [
      "an organization Viewer who is a workspace Admin",
      { orgLevel: 1, wsRole: "workspace_admin" },
    ],
    ["an organization Operator", { orgLevel: 2, wsRole: "workspace_operator" }],
    [
      "a Member with the workspace Viewer role",
      { orgLevel: 3, wsRole: "workspace_viewer" },
    ],
    [
      "a Member with the workspace Operator role",
      { orgLevel: 3, wsRole: "workspace_operator" },
    ],
    ["a Viewer while the workspace loads", { orgLevel: 1, wsReady: false }],
  ])("disables Create a key for %s and keeps the snippet", (_, access) => {
    Object.assign(state, access);
    renderSnippet();
    expect(screen.getByRole("button", { name: "Create a key" })).toBeDisabled();
    expect(screen.getByText(GATEWAY_VIEWER_KEY_REASON)).toBeInTheDocument();
    expect(screen.queryByText(/Create a personal key/)).toBeNull();
    expect(screen.getByTestId("request")).toHaveTextContent("curl example");
  });

  it.each([
    ["a Member", { orgLevel: 3, wsRole: "workspace_member" }],
    [
      "an Admin with the workspace Viewer role",
      { orgLevel: 8, wsRole: "workspace_viewer" },
    ],
    ["an Owner", { orgLevel: 15, wsRole: "Owner" }],
    ["an Admin while the workspace loads", { orgLevel: 8, wsReady: false }],
  ])("offers Create a key for %s", async (_, access) => {
    const user = userEvent.setup();
    Object.assign(state, access);
    renderSnippet();
    expect(screen.queryByText(GATEWAY_VIEWER_KEY_REASON)).toBeNull();
    await createKey(user);
    expect(screen.getByText("synthetic-new-key")).toBeInTheDocument();
  });

  const createButton = () =>
    screen.getByRole("button", { name: "Create a key" });
  const createDialog = () =>
    screen.queryByRole("button", { name: "Finish creation" });

  it.each([
    ["the organization loads", { orgReady: false }],
    ["the organization level loads", { orgLevel: null }],
    ["the workspace role loads", { wsReady: false }],
  ])("keeps Create a key disabled while %s", async (_, loading) => {
    const user = userEvent.setup();
    Object.assign(state, loading);
    const { rerender } = renderSnippet();
    expect(createButton()).toBeDisabled();
    expect(screen.queryByText(GATEWAY_VIEWER_KEY_REASON)).toBeNull();
    expect(screen.getByTestId("request")).toHaveTextContent("curl example");
    // The disabled button takes no pointer events, so userEvent refuses it.
    fireEvent.click(createButton());
    expect(createDialog()).toBeNull();

    Object.assign(state, { orgLevel: 3, orgReady: true, wsReady: true });
    rerender(snippet());
    expect(createDialog()).toBeNull();
    expect(createButton()).toBeEnabled();
    await createKey(user);
    expect(screen.getByText("synthetic-new-key")).toBeInTheDocument();
  });

  it("disables Create a key for a Member without a workspace role", () => {
    state.wsRole = null;
    renderSnippet();
    expect(createButton()).toBeDisabled();
    expect(screen.queryByText(GATEWAY_VIEWER_KEY_REASON)).toBeNull();
    fireEvent.click(createButton());
    expect(createDialog()).toBeNull();
  });

  it("closes an open dialog only when a new check finds a Viewer", async () => {
    const user = userEvent.setup();
    const { rerender } = renderSnippet();
    await user.click(createButton());
    const dialog = createDialog();
    expect(dialog).toBeInTheDocument();

    state.wsReady = false;
    rerender(snippet());
    expect(createDialog()).toBe(dialog);
    expect(createButton()).toBeDisabled();

    state.wsRole = "workspace_viewer";
    state.wsReady = true;
    rerender(snippet());
    expect(createDialog()).toBeNull();
    expect(createButton()).toBeDisabled();

    // Another check does not bring the closed dialog back.
    state.wsReady = false;
    rerender(snippet());
    expect(createDialog()).toBeNull();
  });

  it.each([
    ["a Viewer", { orgLevel: 1 }],
    ["a Member while the workspace role loads", { wsReady: false }],
  ])("lets %s forget a key that is already shown", async (_, access) => {
    const user = userEvent.setup();
    const view = () => (
      <GatewaySnippetKey gatewayId="default">{() => null}</GatewaySnippetKey>
    );
    const { rerender } = render(view());
    await createKey(user);
    Object.assign(state, access);
    rerender(view());
    expect(screen.getByText("synthetic-new-key")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Forget key" }));
    expect(screen.queryByText("synthetic-new-key")).toBeNull();
    expect(screen.getByRole("button", { name: "Create a key" })).toBeDisabled();
  });
});

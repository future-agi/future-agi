import { Route, Routes } from "react-router-dom";
import { QueryClient } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  renderWithRouter,
  screen,
  userEvent,
  waitFor,
} from "src/utils/test-utils";
import IntegrationCard from "../IntegrationCard";
import IntegrationDetail from "../IntegrationDetail";

// Reconnecting, disconnecting, editing, pausing and resuming a connection are
// open to an organization Owner or Admin and an Admin of the workspace
// (can_manage_integrations); GitHub's to the Owner or Admin only
// (can_manage_org_github). Sync Now is open to every Member.

const h = vi.hoisted(() => ({ role: "Owner" }));
const mockGet = vi.fn();
const mockPost = vi.fn();
const mockDelete = vi.fn();

vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return {
    ...actual,
    default: {
      ...actual.default,
      get: (...args) => mockGet(...args),
      post: (...args) => mockPost(...args),
      delete: (...args) => mockDelete(...args),
    },
  };
});
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: {}, role: h.role }),
}));
// Its table has tests of its own.
vi.mock("../IntegrationSyncHistory", () => ({ default: () => null }));

const REASON = "Owner or Admin only";
const ID = "c0a80101-0000-4000-8000-000000000006";

// IntegrationConnectionListSerializer.
const LISTED = {
  id: ID,
  platform: "slack",
  display_name: "Acme workspace",
  host_url: "",
  status: "active",
  status_message: "",
  credentials_unreadable: false,
  external_project_name: "",
  last_synced_at: null,
  total_traces_synced: 0,
  total_spans_synced: 0,
  total_scores_synced: 0,
  backfill_completed: true,
  backfill_progress: {},
  sync_interval_seconds: 300,
  created_at: "2026-12-01T10:00:00Z",
};

// IntegrationConnectionDetailSerializer.
const DETAIL = {
  ...LISTED,
  platform: "langfuse",
  display_name: "Production Langfuse",
  host_url: "https://cloud.langfuse.com",
  external_project_name: "support-bot",
  project: null,
  project_name: null,
  public_key_display: "pk-l****1234",
  secret_key_display: "sk-l****5678",
  sync_cursor: null,
  last_error_notified_at: null,
  backfill_from: null,
  updated_at: "2026-12-01T10:00:00Z",
  created_by: null,
};

const button = (name) => screen.getByRole("button", { name });
const reasonOf = (element) => element.closest(`[aria-label="${REASON}"]`);

const renderAt = (route, element, queryClient) =>
  renderWithRouter(
    <Routes>
      <Route path="/dashboard/settings/integrations" element={element} />
      <Route
        path="/dashboard/settings/integrations/:connectionId"
        element={element}
      />
    </Routes>,
    { route, queryClient },
  );

beforeEach(() => {
  mockGet.mockReset();
  mockPost.mockReset();
  mockDelete.mockReset();
  mockPost.mockResolvedValue({
    data: { status: true, result: { message: "Sync triggered." } },
  });
  mockDelete.mockResolvedValue({
    data: { status: true, result: { deleted: true } },
  });
});

describe("Manage window of a connected action integration", () => {
  const openManage = async (platform, role, allowed = true) => {
    const client = new QueryClient();
    client.setQueryData(["capabilities"], {
      data: {
        display_mode: allowed ? "enterprise" : "oss",
        features: { error_feed: { allowed } },
      },
    });
    h.role = role;
    const user = userEvent.setup();
    renderAt(
      "/dashboard/settings/integrations",
      <IntegrationCard connection={{ ...LISTED, platform }} />,
      client,
    );
    await user.click(screen.getByText("Acme workspace"));
    await screen.findByText("Manage Acme workspace");
    return user;
  };
  it("allows disconnect but locks Slack reconnect without Error Feed", async () => {
    await openManage("slack", "Owner", false);
    expect(screen.getByText(/Error Feed is locked/)).toBeInTheDocument();
    expect(button("Reconnect Slack")).toBeDisabled();
    expect(button("Disconnect")).toBeEnabled();
  });

  const RECONNECT = { slack: "Reconnect Slack", github: "Reconnect GitHub" };
  const controls = (platform) =>
    [RECONNECT[platform], "Disconnect"].filter(Boolean).map(button);

  it.each([
    ["slack", "workspace_member"],
    ["slack", "Member"],
    ["linear", "workspace_member"],
    ["github", "workspace_member"],
    ["github", "workspace_admin"],
  ])("of %s is off for %s, with the reason", async (platform, role) => {
    await openManage(platform, role);
    controls(platform).forEach((control) => {
      expect(control).toBeDisabled();
      expect(reasonOf(control)).not.toBeNull();
    });
    expect(button("Cancel")).toBeEnabled();
  });

  // Undefined: the role has not loaded yet.
  it.each([
    ["slack", "Owner"],
    ["slack", "Admin"],
    ["slack", "workspace_admin"],
    ["slack", undefined],
    ["linear", "workspace_admin"],
    ["github", "Owner"],
    ["github", "Admin"],
    ["github", undefined],
  ])("of %s works for %s", async (platform, role) => {
    const user = await openManage(platform, role);
    controls(platform).forEach((control) => {
      expect(control).toBeEnabled();
      expect(reasonOf(control)).toBeNull();
    });
    await user.click(button("Disconnect"));
    await waitFor(() => expect(mockDelete).toHaveBeenCalledTimes(1));
    expect(mockDelete.mock.calls[0][0]).toContain(ID);
  });
});

describe("A connection's page", () => {
  const openPage = async (status, role) => {
    h.role = role;
    mockGet.mockResolvedValue({
      data: { status: true, result: { ...DETAIL, status } },
    });
    const user = userEvent.setup();
    renderAt(`/dashboard/settings/integrations/${ID}`, <IntegrationDetail />);
    await screen.findByText("Production Langfuse");
    return user;
  };
  const menu = () => button("Integration options menu");

  it.each([
    ["active", "Pause", "workspace_member"],
    ["active", "Pause", "Member"],
    ["paused", "Resume", "workspace_member"],
  ])(
    "(%s) keeps the options and %s off for %s, who can still sync",
    async (status, change, role) => {
      const user = await openPage(status, role);
      [menu(), button(change)].forEach((control) => {
        expect(control).toBeDisabled();
        expect(reasonOf(control)).not.toBeNull();
      });
      await user.click(button("Sync Now"));
      await waitFor(() => expect(mockPost).toHaveBeenCalled());
      expect(mockPost.mock.calls[0][0]).toContain(`${ID}/sync_now/`);
    },
  );

  // A sync is a write in the workspace, which the sign-in refuses a Viewer.
  it.each(["Viewer", "workspace_viewer", "Operator", "workspace_operator"])(
    "keeps Sync Now off for %s, with the reason",
    async (role) => {
      await openPage("active", role);
      expect(button("Sync Now")).toBeDisabled();
      expect(
        screen.getByLabelText(
          "Viewers can't sync an integration. Ask a workspace admin for Member access.",
        ),
      ).toBeInTheDocument();
    },
  );

  // Undefined: the role has not loaded yet.
  it.each([
    ["active", "Pause", "pause", "Owner"],
    ["active", "Pause", "pause", "workspace_admin"],
    ["active", "Pause", "pause", undefined],
    ["paused", "Resume", "resume", "Admin"],
  ])("(%s) lets %s through (%s) for %s", async (status, change, path, role) => {
    const user = await openPage(status, role);
    await user.click(button(change));
    await waitFor(() => expect(mockPost).toHaveBeenCalled());
    expect(mockPost.mock.calls[0][0]).toContain(`${ID}/${path}/`);

    await user.click(menu());
    expect(
      await screen.findByRole("menuitem", { name: "Edit" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "Delete" })).toBeEnabled();
  });
});

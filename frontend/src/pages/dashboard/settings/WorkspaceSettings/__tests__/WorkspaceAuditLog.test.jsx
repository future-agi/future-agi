/* eslint-disable react/prop-types */
import React from "react";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";

const mockAxiosGet = vi.fn();
const mockEnqueueSnackbar = vi.fn();
const mockAuditConfig = { configured: true };
const mockAuthState = { user: { organization_role: "Owner" } };
const mockWorkspaceState = {
  workspace: {
    id: "ws-1",
    name: "Core Workspace",
    user_ws_level: 8,
  },
};

vi.mock("react-helmet-async", () => ({
  Helmet: ({ children }) => <>{children}</>,
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mockAxiosGet(...args),
  },
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => mockAuthState,
}));

vi.mock("src/api/workspaces/list", () => ({
  useWorkspaceFromList: () => mockWorkspaceState,
}));

vi.mock("src/api/develop/dataset-access", () => ({
  isAuditLogConfigured: () => mockAuditConfig.configured,
}));

vi.mock("src/sections/common/Audit/AuditDrawer", () => ({
  AuditLogPanel: ({ scope, title }) => (
    <div data-testid="mock-workspace-audit-panel">
      WorkspaceAudit:{scope}:{title}
    </div>
  ),
}));

import { handleError } from "src/utils/queryErrorHandler";
import { CONTACT_URL } from "src/components/oss-upgrade-gate/constants";
import WorkspaceAuditLog from "../WorkspaceAuditLog";

function renderAt(initialEntry, routePath) {
  // The app's own cache-wide error handler, which toasts a failed read.
  const client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route path={routePath} element={<WorkspaceAuditLog />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const SAMPLE_ORG_EVENTS = {
  data: {
    result: {
      results: [
        {
          id: "evt-1",
          organization_id: "org-1",
          actor_id: "u-1",
          actor_email: "admin@example.com",
          action: "gateway_api_key.created",
          scope: "gateway",
          target_id: "key-1",
          changes: { name: "prod-key" },
          metadata: { key_prefix: "sk-gw-abc" },
          created_at: "2026-12-12T08:00:00Z",
        },
        {
          id: "evt-2",
          organization_id: "org-1",
          actor_id: "u-1",
          actor_email: "admin@example.com",
          action: "two_factor.totp_enabled",
          scope: "organization",
          target_id: "u-1",
          changes: {},
          metadata: {},
          created_at: "2026-12-12T07:30:00Z",
        },
      ],
      total: 2,
      limit: 50,
      offset: 0,
    },
  },
};

// The API client rejects with the response body, flat, plus statusCode; the
// body is custom_exception_handler's (futureagi/accounts/authentication.py).
const refusedFeature = (code, message, extra = {}) => ({
  status: false,
  type: "entitlement_error",
  code,
  detail: message,
  message,
  error: { code, message, detail: { feature: "audit_logs" } },
  result: message,
  attr: "feature",
  details: { feature: ["audit_logs"] },
  upgrade_required: true,
  ...extra,
  statusCode: 402,
  transportCode: "ERR_BAD_REQUEST",
});

// The refusal of a plan without audit logs (futureagi/tfc/capabilities).
const PLAN_WITHOUT_AUDIT_LOGS = refusedFeature(
  "PLAN_FEATURE_MISSING",
  "Audit Logs isn't included in your plan.",
  { upgrade_cta: { text: "Add Security Pack", plan: "business" } },
);

describe("WorkspaceAuditLog — workspace & organization audit views", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockAuthState.user = { organization_role: "Owner" };
    mockWorkspaceState.workspace = {
      id: "ws-1",
      name: "Core Workspace",
      user_ws_level: 8,
    };
    mockAxiosGet.mockResolvedValue(SAMPLE_ORG_EVENTS);
    mockAuditConfig.configured = true;
  });

  it("denies non-admin members on workspace audit route", () => {
    mockAuthState.user = { organization_role: "Member" };
    mockWorkspaceState.workspace = {
      id: "ws-1",
      name: "Core Workspace",
      user_ws_level: 3,
    };

    renderAt(
      "/dashboard/settings/workspace/ws-1/audit-log",
      "/dashboard/settings/workspace/:workspaceId/audit-log",
    );

    expect(screen.getByTestId("workspace-audit-denied")).toBeInTheDocument();
    expect(mockAxiosGet).not.toHaveBeenCalled();
  });

  it("lets org admins switch from Workspace audit to Organization audit backed by /accounts/organization/audit-logs/", async () => {
    renderAt(
      "/dashboard/settings/workspace/ws-1/audit-log",
      "/dashboard/settings/workspace/:workspaceId/audit-log",
    );

    expect(screen.getByTestId("mock-workspace-audit-panel")).toHaveTextContent(
      "WorkspaceAudit:workspace:ws-1:Core Workspace",
    );

    fireEvent.click(screen.getByTestId("audit-tab-organization"));

    await waitFor(() => {
      expect(mockAxiosGet).toHaveBeenCalledWith(
        "/accounts/organization/audit-logs/",
        expect.objectContaining({
          params: expect.objectContaining({ limit: 50, offset: 0 }),
        }),
      );
    });

    expect(
      await screen.findByText("Created gateway API key"),
    ).toBeInTheDocument();
    expect(screen.getByText("Enabled authenticator 2FA")).toBeInTheDocument();
  });

  it("opens Organization audit pre-filtered to Gateway API keys from deep link", async () => {
    renderAt(
      "/dashboard/settings/audit-log?tab=organization&category=gateway_keys",
      "/dashboard/settings/audit-log",
    );

    await waitFor(() => {
      expect(mockAxiosGet).toHaveBeenCalledWith(
        "/accounts/organization/audit-logs/",
        expect.any(Object),
      );
    });

    expect(
      await screen.findByText("Created gateway API key"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Enabled authenticator 2FA"),
    ).not.toBeInTheDocument();
  });

  it("denies non-admin members on org-level /dashboard/settings/audit-log route", () => {
    mockAuthState.user = { organization_role: "Member" };

    renderAt("/dashboard/settings/audit-log", "/dashboard/settings/audit-log");

    expect(screen.getByTestId("workspace-audit-denied")).toBeInTheDocument();
    expect(mockAxiosGet).not.toHaveBeenCalled();
  });

  it("shows org admins the Organization audit log without a Workspace tab when the audit log route is absent", async () => {
    mockAuditConfig.configured = false;

    renderAt(
      "/dashboard/settings/workspace/ws-1/audit-log",
      "/dashboard/settings/workspace/:workspaceId/audit-log",
    );

    expect(
      await screen.findByTestId("organization-audit-log-panel"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("audit-tab-workspace")).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("mock-workspace-audit-panel"),
    ).not.toBeInTheDocument();
    expect(
      await screen.findByText("Created gateway API key"),
    ).toBeInTheDocument();
  });

  it("tells workspace admins the workspace audit log is unavailable when the route is absent", () => {
    mockAuditConfig.configured = false;
    mockAuthState.user = { organization_role: "Member" };

    renderAt(
      "/dashboard/settings/workspace/ws-1/audit-log",
      "/dashboard/settings/workspace/:workspaceId/audit-log",
    );

    expect(
      screen.getByTestId("workspace-audit-unavailable"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("mock-workspace-audit-panel"),
    ).not.toBeInTheDocument();
    expect(mockAxiosGet).not.toHaveBeenCalled();
  });

  it("keeps Load more in the empty state and pages by offset past the first 200 events", async () => {
    const filler = (offset) =>
      Array.from({ length: 50 }, (_, i) => ({
        id: `evt-2fa-${offset + i}`,
        organization_id: "org-1",
        actor_id: "u-1",
        actor_email: "admin@example.com",
        action: "two_factor.totp_enabled",
        scope: "organization",
        target_id: "u-1",
        changes: {},
        metadata: {},
        created_at: "2026-12-12T07:30:00Z",
      }));
    mockAxiosGet.mockImplementation((_url, { params }) => {
      const results =
        params.offset === 250
          ? [SAMPLE_ORG_EVENTS.data.result.results[0]]
          : filler(params.offset);
      return Promise.resolve({
        data: {
          result: {
            results,
            total: 251,
            limit: params.limit,
            offset: params.offset,
          },
        },
      });
    });

    renderAt(
      "/dashboard/settings/audit-log?tab=organization&category=gateway_keys",
      "/dashboard/settings/audit-log",
    );

    expect(await screen.findByTestId("org-audit-empty")).toHaveTextContent(
      "No matching events in the 50 most recent of 251",
    );

    for (const offset of [50, 100, 150, 200, 250]) {
      fireEvent.click(await screen.findByTestId("org-audit-load-more"));
      await waitFor(() => {
        expect(mockAxiosGet).toHaveBeenCalledWith(
          "/accounts/organization/audit-logs/",
          expect.objectContaining({
            params: expect.objectContaining({ limit: 50, offset }),
          }),
        );
      });
    }

    expect(
      await screen.findByText("Created gateway API key"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("org-audit-load-more")).not.toBeInTheDocument();
  });

  it("hides raw internal event codes and formats scope and expanded detail fields cleanly", async () => {
    mockAxiosGet.mockResolvedValue({
      data: {
        result: {
          results: [
            {
              id: "evt-rm-1",
              organization_id: "org-1",
              actor_id: "u-1",
              actor_email: "owner@example.com",
              action: "workspace_member.removed",
              scope: "workspace",
              target_id: "u-2",
              changes: {
                ws_level: { old: 8, new: 3 },
                is_active: false,
                db_table: "accounts_workspace_membership",
              },
              metadata: {
                workspace_name: "Core Workspace",
                workspace_id: "ws-1",
                target_email: "removed@example.com",
                user_id: "u-2",
                record_id: "rec-99",
              },
              created_at: "2026-12-12T09:00:00Z",
            },
            {
              id: "evt-key-1",
              organization_id: "org-1",
              actor_id: "u-1",
              actor_email: "owner@example.com",
              action: "api_key.created",
              scope: "organization",
              target_id: "k-1",
              changes: {},
              metadata: { key_prefix: "fi-live-1234" },
              created_at: "2026-12-12T08:30:00Z",
            },
          ],
          total: 2,
          limit: 50,
          offset: 0,
        },
      },
    });

    renderAt("/dashboard/settings/audit-log", "/dashboard/settings/audit-log");

    expect(
      await screen.findByText("Removed workspace member"),
    ).toBeInTheDocument();
    expect(screen.getByText("Created API key")).toBeInTheDocument();
    expect(
      screen.queryByText("workspace_member.removed"),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("api_key.created")).not.toBeInTheDocument();
    expect(screen.getByText("Workspace")).toBeInTheDocument();
    expect(screen.getByText("Organization")).toBeInTheDocument();

    const rows = screen.getAllByTestId("org-audit-entry");
    fireEvent.click(rows[0].querySelector("[role='button']"));

    const details = await screen.findByTestId("org-audit-entry-details");
    expect(details).toHaveTextContent("Workspace role");
    expect(details).toHaveTextContent("Admin → Member");
    expect(details).toHaveTextContent("Status");
    expect(details).toHaveTextContent("Inactive");
    expect(details).toHaveTextContent("Member email");
    expect(details).toHaveTextContent("removed@example.com");
    expect(details).not.toHaveTextContent("db_table");
    expect(details).not.toHaveTextContent("accounts_workspace_membership");
    expect(details).not.toHaveTextContent("record_id");
    expect(details).not.toHaveTextContent("ws-1");
  });

  it("says which plans have audit logs, with a link to Plans & Pricing, when the plan has none", async () => {
    mockAxiosGet.mockRejectedValue(PLAN_WITHOUT_AUDIT_LOGS);

    renderAt("/dashboard/settings/audit-log", "/dashboard/settings/audit-log");

    expect(
      await screen.findByText(
        "Audit logs are part of the Security Pack or Enterprise.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Plans & Pricing" }),
    ).toHaveAttribute("href", "/dashboard/settings/pricing");
    expect(
      screen.queryByText("Could not load organization audit logs."),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Retry" }),
    ).not.toBeInTheDocument();

    // No error toast beside it, from the cache's handler or the API client.
    expect(mockEnqueueSnackbar).not.toHaveBeenCalled();
    expect(mockAxiosGet).toHaveBeenCalledWith(
      "/accounts/organization/audit-logs/",
      expect.objectContaining({ upgradeRefusalHandled: true }),
    );
  });

  it("says the same on the Organization tab of a workspace's audit log", async () => {
    mockAxiosGet.mockRejectedValue(PLAN_WITHOUT_AUDIT_LOGS);

    renderAt(
      "/dashboard/settings/workspace/ws-1/audit-log?tab=organization",
      "/dashboard/settings/workspace/:workspaceId/audit-log",
    );

    expect(
      await screen.findByTestId("org-audit-plan-required"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Retry" }),
    ).not.toBeInTheDocument();
  });

  it.each([
    ["EE_CODE_UNAVAILABLE", "Talk to us", CONTACT_URL],
    ["LICENSE_MISSING", "Manage license", "/dashboard/settings/ee-licenses"],
    [
      "LICENSE_FEATURE_MISSING",
      "Manage license",
      "/dashboard/settings/ee-licenses",
    ],
    ["LICENSE_EXPIRED", "Manage license", "/dashboard/settings/ee-licenses"],
  ])("shows license guidance for %s", async (code, label, href) => {
    mockAuthState.user = { organization_role: "Admin" };
    mockAxiosGet.mockRejectedValue(refusedFeature(code, "Audit Logs"));

    renderAt("/dashboard/settings/audit-log", "/dashboard/settings/audit-log");

    const notice = await screen.findByTestId("org-audit-license-required");
    expect(notice).toHaveTextContent(
      "A license is required to view the audit log",
    );
    expect(notice).toHaveTextContent("still records audit events");
    expect(screen.getByRole("link", { name: label })).toHaveAttribute(
      "href",
      href,
    );
    expect(screen.queryByText("Retry")).not.toBeInTheDocument();
    expect(screen.queryByTestId("org-audit-list")).not.toBeInTheDocument();
    expect(mockEnqueueSnackbar).not.toHaveBeenCalled();
  });

  it("keeps Retry when the plan check itself could not run, though that is a 402 too", async () => {
    // futureagi/tfc/ee_gating.py, _try_capability_service.
    mockAxiosGet.mockRejectedValueOnce(
      refusedFeature(
        "ENTITLEMENT_DENIED",
        "Feature entitlement service is unavailable.",
      ),
    );

    renderAt("/dashboard/settings/audit-log", "/dashboard/settings/audit-log");

    expect(
      await screen.findByText("Could not load organization audit logs."),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("org-audit-plan-required"),
    ).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    expect(
      await screen.findByText("Created gateway API key"),
    ).toBeInTheDocument();
  });

  it("keeps the events it has when the next page fails, and tries that page again", async () => {
    const [first, second] = SAMPLE_ORG_EVENTS.data.result.results;
    const page = (results, offset) => ({
      data: { result: { results, total: 2, limit: 50, offset } },
    });
    mockAxiosGet.mockResolvedValueOnce(page([first], 0));
    mockAxiosGet.mockRejectedValueOnce({ statusCode: 503 });
    renderAt("/dashboard/settings/audit-log", "/dashboard/settings/audit-log");

    fireEvent.click(await screen.findByTestId("org-audit-load-more"));
    expect(
      await screen.findByTestId("org-audit-load-more-error"),
    ).toBeInTheDocument();
    expect(screen.getByText("Created gateway API key")).toBeInTheDocument();
    expect(
      screen.queryByText("Could not load organization audit logs."),
    ).toBeNull();

    mockAxiosGet.mockResolvedValueOnce(page([second], 1));
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(
      await screen.findByText("Enabled authenticator 2FA"),
    ).toBeInTheDocument();
    expect(screen.getByText("Created gateway API key")).toBeInTheDocument();
    expect(
      mockAxiosGet.mock.calls.map(([, { params }]) => params.offset),
    ).toEqual([0, 1, 1]);
  });
});

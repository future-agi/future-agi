/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";

const mockAxiosGet = vi.fn();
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

vi.mock("src/sections/common/Audit/AuditDrawer", () => ({
  AuditLogPanel: ({ scope, title }) => (
    <div data-testid="mock-workspace-audit-panel">
      WorkspaceAudit:{scope}:{title}
    </div>
  ),
}));

import WorkspaceAuditLog from "../WorkspaceAuditLog";

function renderAt(initialEntry, routePath) {
  const client = new QueryClient({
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

  it("keeps Load more when the filtered first page is empty but older rows exist", async () => {
    const page = (n, offset = 0) =>
      Array.from({ length: n }, (_, i) => ({
        id: `evt-${offset + i}`,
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
      const results = page(params.limit);
      if (params.limit > 50) {
        results[60] = {
          ...results[60],
          action: "gateway_api_key.revoked",
        };
      }
      return Promise.resolve({
        data: {
          result: { results, total: 500, limit: params.limit, offset: 0 },
        },
      });
    });

    renderAt(
      "/dashboard/settings/audit-log?tab=organization&category=gateway_keys",
      "/dashboard/settings/audit-log",
    );

    expect(await screen.findByTestId("org-audit-empty")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));

    expect(
      await screen.findByText("Revoked gateway API key"),
    ).toBeInTheDocument();
    await waitFor(() => {
      expect(mockAxiosGet).toHaveBeenLastCalledWith(
        "/accounts/organization/audit-logs/",
        expect.objectContaining({
          params: expect.objectContaining({ limit: 100 }),
        }),
      );
    });
  });

  it("hides Load more once the 200-row reader cap is reached", async () => {
    mockAxiosGet.mockImplementation((_url, { params }) =>
      Promise.resolve({
        data: {
          result: {
            results: Array.from({ length: params.limit }, (_, i) => ({
              ...SAMPLE_ORG_EVENTS.data.result.results[0],
              id: `evt-${i}`,
            })),
            total: 500,
            limit: params.limit,
            offset: 0,
          },
        },
      }),
    );

    renderAt("/dashboard/settings/audit-log", "/dashboard/settings/audit-log");

    for (const nextLimit of [100, 150, 200]) {
      fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
      await waitFor(() => {
        expect(mockAxiosGet).toHaveBeenLastCalledWith(
          "/accounts/organization/audit-logs/",
          expect.objectContaining({
            params: expect.objectContaining({ limit: nextLimit }),
          }),
        );
      });
    }
    await waitFor(() => {
      expect(screen.getAllByTestId("org-audit-entry")).toHaveLength(200);
    });
    expect(
      screen.queryByRole("button", { name: "Load more" }),
    ).not.toBeInTheDocument();
  });

  it("denies non-admin members on org-level /dashboard/settings/audit-log route", () => {
    mockAuthState.user = { organization_role: "Member" };

    renderAt("/dashboard/settings/audit-log", "/dashboard/settings/audit-log");

    expect(screen.getByTestId("workspace-audit-denied")).toBeInTheDocument();
    expect(mockAxiosGet).not.toHaveBeenCalled();
  });
});

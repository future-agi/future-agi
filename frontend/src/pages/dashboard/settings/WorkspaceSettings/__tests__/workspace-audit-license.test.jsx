// The Workspace tab of Settings › Audit log without a license, with the real
// panel over a mocked API client.
/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";

const h = vi.hoisted(() => ({
  get: vi.fn(),
  enqueueSnackbar: vi.fn(),
  auth: { user: { organization_role: "Owner" } },
}));

vi.mock("react-helmet-async", () => ({
  Helmet: ({ children }) => <>{children}</>,
}));
vi.mock("src/utils/axios", () => ({
  default: { get: h.get },
  endpoints: { develop: { auditLog: "/model-hub/audit/" } },
}));
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => h.auth }));
vi.mock("src/api/workspaces/list", () => ({
  useWorkspaceFromList: () => ({
    workspace: { id: "ws-1", name: "Core Workspace", user_ws_level: 8 },
  }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: h.enqueueSnackbar,
}));

import { CONTACT_URL } from "src/components/oss-upgrade-gate/constants";
import { AuditLogPanel } from "src/sections/common/Audit/AuditDrawer";
import WorkspaceAuditLog from "../WorkspaceAuditLog";

const LICENSE_PAGE = "/dashboard/settings/ee-licenses";

// The API client rejects with the response body, flat, plus statusCode.
const refused = (code) => ({
  status: false,
  type: "entitlement_error",
  code,
  message: "Audit Logs",
  error: { code, message: "Audit Logs", detail: { feature: "audit_logs" } },
  upgrade_required: true,
  statusCode: 402,
});
const OUTAGE = { statusCode: 503 };

const HISTORY = {
  data: {
    entries: [
      {
        id: "version:1",
        at: "2026-12-12T08:00:00Z",
        action: "dataset.version_saved",
        action_label: "saved a version",
        actor: { id: "u-1", name: "Maya Chen" },
        scope: { kind: "dataset", id: "d-1", name: "Golden set" },
        diff: [],
      },
    ],
    total: 1,
    groups: [],
    actors: [{ id: "u-1", name: "Maya Chen" }],
    coverage: { complete: false, notice: "Some events are not recorded." },
    next_cursor: null,
  },
};

let client;

function openWorkspaceAuditLog() {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter
        initialEntries={["/dashboard/settings/workspace/ws-1/audit-log"]}
      >
        <Routes>
          <Route
            path="/dashboard/settings/workspace/:workspaceId/audit-log"
            element={<WorkspaceAuditLog />}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const refreshAuditLog = () =>
  act(async () => {
    await client.invalidateQueries({ queryKey: ["audit"] });
  });

function expectHistoryHidden() {
  expect(screen.queryByTestId("audit-entry")).not.toBeInTheDocument();
  expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
  expect(screen.queryByTestId("audit-export-csv")).not.toBeInTheDocument();
  expect(
    screen.queryByText("Some events are not recorded."),
  ).not.toBeInTheDocument();
}

function expectNoAuditLog() {
  expectHistoryHidden();
  expect(
    screen.queryByRole("button", { name: "Retry" }),
  ).not.toBeInTheDocument();
}

describe("the Workspace audit log without a license", () => {
  beforeEach(() => {
    h.get.mockReset();
    h.enqueueSnackbar.mockReset();
    h.auth.user = { organization_role: "Owner" };
  });

  it.each([
    ["EE_CODE_UNAVAILABLE", "Talk to us", CONTACT_URL],
    ["LICENSE_MISSING", "Manage license", LICENSE_PAGE],
    ["LICENSE_FEATURE_MISSING", "Manage license", LICENSE_PAGE],
    ["LICENSE_EXPIRED", "Manage license", LICENSE_PAGE],
  ])("shows only the license card for %s", async (code, label, href) => {
    h.get.mockRejectedValue(refused(code));

    openWorkspaceAuditLog();

    const card = await screen.findByTestId("workspace-audit-license-required");
    expect(card).toHaveTextContent(
      "A license is required to view the audit log",
    );
    expect(card).toHaveTextContent("still records audit events");
    expect(screen.getByRole("link", { name: label })).toHaveAttribute(
      "href",
      href,
    );
    expectNoAuditLog();
    // The card says it, so the API client shows no toast as well.
    expect(h.get).toHaveBeenCalledWith(
      "/model-hub/audit/",
      expect.objectContaining({
        params: expect.objectContaining({ scope: "workspace:ws-1" }),
        upgradeRefusalHandled: true,
      }),
    );
    expect(h.enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("shows the same card as the Organization tab", async () => {
    h.get.mockRejectedValue(refused("LICENSE_MISSING"));
    openWorkspaceAuditLog();
    const workspaceCard = (
      await screen.findByTestId("workspace-audit-license-required")
    ).textContent;

    fireEvent.click(screen.getByTestId("audit-tab-organization"));

    expect(
      await screen.findByTestId("org-audit-license-required"),
    ).toHaveTextContent(workspaceCard);
  });

  it("shows the card to a workspace admin who is not an organization admin", async () => {
    h.auth.user = { organization_role: "Member" };
    h.get.mockRejectedValue(refused("LICENSE_MISSING"));

    openWorkspaceAuditLog();

    expect(
      await screen.findByTestId("workspace-audit-license-required"),
    ).toBeInTheDocument();
    expectNoAuditLog();
  });

  it("names the plans that have audit logs when the cloud plan has none", async () => {
    h.get.mockRejectedValue(refused("PLAN_FEATURE_MISSING"));

    openWorkspaceAuditLog();

    expect(
      await screen.findByTestId("workspace-audit-plan-required"),
    ).toHaveTextContent(
      "Audit logs are part of the Security Pack or Enterprise.",
    );
    expect(
      screen.getByRole("link", { name: "Plans & Pricing" }),
    ).toHaveAttribute("href", "/dashboard/settings/pricing");
    expectNoAuditLog();
  });

  it("keeps Retry when the license check itself could not run", async () => {
    h.get.mockRejectedValueOnce(refused("ENTITLEMENT_DENIED"));
    openWorkspaceAuditLog();

    const retry = await screen.findByRole("button", { name: "Retry" });
    expect(
      screen.queryByTestId("workspace-audit-license-required"),
    ).not.toBeInTheDocument();

    h.get.mockResolvedValueOnce(HISTORY);
    fireEvent.click(retry);

    expect(await screen.findByTestId("audit-entry")).toHaveTextContent(
      "Maya Chen saved a version",
    );
    expect(screen.getByTestId("audit-export-csv")).toHaveTextContent(
      "Export recorded CSV",
    );
  });

  it("takes the loaded entries away when the license ends", async () => {
    h.get.mockResolvedValueOnce(HISTORY);
    openWorkspaceAuditLog();
    await screen.findByTestId("audit-entry");

    h.get.mockRejectedValue(refused("LICENSE_EXPIRED"));
    await refreshAuditLog();

    expect(
      await screen.findByTestId("workspace-audit-license-required"),
    ).toBeInTheDocument();
    expectNoAuditLog();
  });

  it("shows the card, and saves no file, when an export is refused", async () => {
    h.get.mockResolvedValueOnce(HISTORY);
    openWorkspaceAuditLog();
    await screen.findByTestId("audit-entry");

    h.get.mockRejectedValue(refused("LICENSE_EXPIRED"));
    fireEvent.click(screen.getByTestId("audit-export-csv"));

    expect(
      await screen.findByTestId("workspace-audit-license-required"),
    ).toBeInTheDocument();
    expectNoAuditLog();
    await waitFor(() => expect(h.get).toHaveBeenCalledTimes(3));
    expect(h.enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("saves no file when a later page of an export is refused", async () => {
    const download = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});
    onTestFinished(() => download.mockRestore());
    const firstOfTwo = {
      data: { ...HISTORY.data, total: 2, next_cursor: "next" },
    };
    h.get
      .mockResolvedValueOnce(HISTORY)
      .mockResolvedValueOnce(firstOfTwo)
      .mockRejectedValue(refused("LICENSE_EXPIRED"));
    openWorkspaceAuditLog();
    await screen.findByTestId("audit-entry");

    fireEvent.click(screen.getByTestId("audit-export-csv"));

    expect(
      await screen.findByTestId("workspace-audit-license-required"),
    ).toBeInTheDocument();
    expectNoAuditLog();
    await waitFor(() => expect(h.get).toHaveBeenCalledTimes(4));
    expect(h.get.mock.calls[2][1].params.cursor).toBe("next");
    expect(download).not.toHaveBeenCalled();
    expect(h.enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("keeps the history hidden when the read after a refused export fails", async () => {
    h.get
      .mockResolvedValueOnce(HISTORY)
      .mockRejectedValueOnce(refused("LICENSE_EXPIRED"))
      .mockRejectedValue(OUTAGE);
    openWorkspaceAuditLog();
    await screen.findByTestId("audit-entry");

    fireEvent.click(screen.getByTestId("audit-export-csv"));

    await screen.findByRole("button", { name: "Retry" });
    expect(
      screen.getByTestId("workspace-audit-license-required"),
    ).toBeInTheDocument();
    expectHistoryHidden();
    expect(h.get).toHaveBeenCalledTimes(3);
  });

  it("keeps the history hidden when a read after a refused one fails", async () => {
    h.get
      .mockResolvedValueOnce(HISTORY)
      .mockRejectedValueOnce(refused("LICENSE_EXPIRED"))
      .mockRejectedValue(OUTAGE);
    openWorkspaceAuditLog();
    await screen.findByTestId("audit-entry");

    await refreshAuditLog();
    await screen.findByTestId("workspace-audit-license-required");
    expectNoAuditLog();
    // Nor does a page stay cached, where the same filters would find it.
    const cached = client.getQueriesData({ queryKey: ["audit"] });
    expect(cached.filter(([, data]) => data)).toEqual([]);

    await refreshAuditLog();
    await screen.findByRole("button", { name: "Retry" });
    expect(
      screen.getByTestId("workspace-audit-license-required"),
    ).toBeInTheDocument();
    expectHistoryHidden();
    expect(h.get).toHaveBeenCalledTimes(3);
  });

  it.each([
    [
      "Retry",
      () => fireEvent.click(screen.getByRole("button", { name: "Retry" })),
    ],
    ["a refresh", refreshAuditLog],
  ])("shows the log again once %s succeeds", async (_name, readAgain) => {
    h.get
      .mockResolvedValueOnce(HISTORY)
      .mockRejectedValueOnce(refused("LICENSE_EXPIRED"))
      .mockRejectedValueOnce(OUTAGE)
      .mockResolvedValueOnce(HISTORY)
      .mockRejectedValue(OUTAGE);
    openWorkspaceAuditLog();
    await screen.findByTestId("audit-entry");
    fireEvent.click(screen.getByTestId("audit-export-csv"));
    await screen.findByRole("button", { name: "Retry" });
    expectHistoryHidden();

    await readAgain();

    expect(await screen.findByTestId("audit-entry")).toHaveTextContent(
      "Maya Chen saved a version",
    );
    expect(screen.getAllByRole("combobox")).toHaveLength(3);
    expect(screen.getByTestId("audit-export-csv")).toBeEnabled();
    expect(
      screen.queryByTestId("workspace-audit-license-required"),
    ).not.toBeInTheDocument();
    expect(h.get).toHaveBeenCalledTimes(4);

    // The refusal is over, so an outage keeps what was loaded, as usual.
    await refreshAuditLog();
    await screen.findByRole("button", { name: "Retry" });
    expect(screen.getByTestId("audit-entry")).toBeInTheDocument();
    expect(
      screen.queryByTestId("workspace-audit-license-required"),
    ).not.toBeInTheDocument();
  });

  it("does not carry a refusal over to another workspace", async () => {
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const panel = (scope) => (
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <AuditLogPanel scope={scope} />
        </MemoryRouter>
      </QueryClientProvider>
    );
    h.get
      .mockResolvedValueOnce(HISTORY)
      .mockRejectedValueOnce(refused("LICENSE_EXPIRED"))
      .mockRejectedValue(OUTAGE);
    const { rerender } = render(panel("workspace:ws-1"));
    await screen.findByTestId("audit-entry");
    await refreshAuditLog();
    await screen.findByTestId("workspace-audit-license-required");

    rerender(panel("workspace:ws-2"));

    await screen.findByRole("button", { name: "Retry" });
    expect(
      screen.queryByTestId("workspace-audit-license-required"),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("audit-entry")).not.toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Person" }));
    await screen.findByRole("option", { name: "Anyone" });
    expect(
      screen.queryByRole("option", { name: "Maya Chen" }),
    ).not.toBeInTheDocument();
  });
});

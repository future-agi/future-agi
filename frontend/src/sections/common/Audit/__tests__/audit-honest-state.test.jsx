// The real and prototype audit panels share the scoped read contract.
// A disabled panel still sends no request.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent } from "@testing-library/react";
import { act, cleanup, render, screen, waitFor } from "src/utils/test-utils";
import { saveFile } from "src/sections/common/export/datasetExport";
import { notify } from "src/sections/common/ux/toast";
import examples from "src/api/contracts/__tests__/fixtures/dataset-audit.json";
import { setRealBackendForTests } from "src/sections/develop/realBackendCaps";
import AuditDrawer, { AuditLogPanel } from "../AuditDrawer";
import { workspaceAuditScope } from "../auditModel";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get },
  endpoints: { develop: { w4: { audit: "/model-hub/audit/" } } },
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/export/datasetExport", () => ({
  saveFile: vi.fn(),
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: vi.fn() }));

const AUDIT_PATH = "/model-hub/audit/";
const HONEST =
  "Audit events are not recorded on this server. A row's changes are listed in its Activity tab.";
const EMPTY_PAGE = {
  data: { entries: [], total: 0, groups: [], actors: [], next_cursor: null },
};
const auditReads = () => get.mock.calls.filter(([url]) => url === AUDIT_PATH);

let client;
beforeEach(() => {
  get.mockReset();
  saveFile.mockClear();
  notify.mockClear();
  get.mockResolvedValue(EMPTY_PAGE);
  client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false },
    },
  });
});
afterEach(() => {
  setRealBackendForTests(null);
  cleanup();
  client.clear();
});

const withClient = (ui) =>
  render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);

// DatasetHeaderBar: ⋯ "Audit log" and Command-K "Open the dataset's audit log".
const openDatasetDrawer = () =>
  withClient(
    <AuditDrawer
      open
      onClose={vi.fn()}
      scope="dataset:d1"
      title="Golden set"
    />,
  );
// WorkspaceAuditLog: Settings › Audit log.
const openWorkspacePage = () =>
  withClient(
    <AuditLogPanel scope={workspaceAuditScope("ws1")} title="Support Agents" />,
  );

describe("audit log on the real backend", () => {
  it.each([
    ["the dataset drawer", openDatasetDrawer, "dataset:d1"],
    ["the workspace page", openWorkspacePage, "workspace:ws1"],
  ])("%s reads the scoped history", async (_label, open, scope) => {
    setRealBackendForTests(true);
    open();

    await waitFor(() => expect(auditReads()).toHaveLength(1));
    expect(auditReads()[0][1].params.scope).toBe(scope);
    expect(
      await screen.findByText("Nothing matches these filters."),
    ).toBeVisible();
    expect(screen.getByRole("combobox", { name: "Action" })).toBeVisible();
    expect(screen.getByTestId("audit-export-csv")).toBeDisabled();
    expect(screen.queryByText(HONEST)).not.toBeInTheDocument();
    expect(get).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["the dataset drawer", openDatasetDrawer],
    ["the workspace page", openWorkspacePage],
  ])(
    "%s discloses incomplete coverage even for no matches",
    async (_label, open) => {
      setRealBackendForTests(true);
      get.mockResolvedValue(examples.empty);
      open();

      expect(
        await screen.findByText(examples.empty.data.coverage.notice),
      ).toBeVisible();
      expect(
        screen.getByText("No recorded events match these filters."),
      ).toBeVisible();
      expect(screen.queryByText("Nothing matches these filters.")).toBeNull();
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Zero matches do not establish that no action occurred.",
      );
    },
  );

  it("exports recorded entries without claiming complete coverage", async () => {
    setRealBackendForTests(true);
    get.mockResolvedValue(examples.saved);
    openDatasetDrawer();
    const button = await screen.findByRole("button", {
      name: "Export recorded CSV",
    });
    expect(button).toBeEnabled();
    fireEvent.click(button);
    await waitFor(() => expect(saveFile).toHaveBeenCalledTimes(1));
    expect(saveFile.mock.calls[0][0].name).toBe(
      "recorded-audit-log-golden-set.csv",
    );
    expect(notify).toHaveBeenCalledWith(
      "Saved recorded-audit-log-golden-set.csv · 1 entries · incomplete history",
      { variant: "warning", key: "audit-export" },
    );
    expect(get).toHaveBeenCalledTimes(2);
  });

  it("does not fetch while the panel is disabled", async () => {
    setRealBackendForTests(true);
    withClient(<AuditLogPanel scope="dataset:d1" enabled={false} />);
    await act(async () => {});
    expect(auditReads()).toHaveLength(0);
  });
});

describe("audit log in the prototype", () => {
  it.each([
    ["the dataset drawer", openDatasetDrawer, "dataset:d1"],
    ["Settings › Audit log", openWorkspacePage, "workspace:ws1"],
  ])("%s still reads the audit log", async (_label, open, scope) => {
    setRealBackendForTests(false);
    open();

    await waitFor(() => expect(auditReads()).toHaveLength(1));
    expect(auditReads()[0][1].params.scope).toBe(scope);
    expect(
      await screen.findByText("Nothing matches these filters."),
    ).toBeVisible();
    expect(screen.getByRole("combobox", { name: "Action" })).toBeVisible();
    expect(screen.queryByText(HONEST)).not.toBeInTheDocument();
  });
});

// Blob-level regression test for audit CSV export (OME-1854).
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";

const h = vi.hoisted(() => ({
  fetchAllAudit: vi.fn(),
  enqueueSnackbar: vi.fn(),
  page: null,
}));

vi.mock("src/api/develop/dataset-access", () => ({
  isAuditLogConfigured: () => true,
  useAuditInfinite: () => h.page,
  fetchAllAudit: (...args) => h.fetchAllAudit(...args),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: (...args) => h.enqueueSnackbar(...args),
}));

const { AuditLogPanel } = await import("../AuditDrawer");

const sampleEntry = (overrides = {}) => ({
  id: "e1",
  at: "2026-10-23T10:01:00.000Z",
  action: "dataset.access_changed",
  action_label: "changed access",
  actor: { id: "u1", name: "Maya Chen" },
  scope: { kind: "dataset", id: "d1", name: "Support agent, \"golden\" set" },
  target: { id: "u2", label: "Asha Rao" },
  summary: "Asha Rao: View -> Edit",
  changes: { before: { level: "view" }, after: { level: "edit" } },
  note: "=1+1",
  diff: [],
  ...overrides,
});

const readBlobText = (blob) =>
  typeof blob.text === "function"
    ? blob.text()
    : new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result ?? ""));
        reader.onerror = () => reject(reader.error);
        reader.readAsText(blob);
      });

let capturedBlobs = [];
let origCreateObjectURL;
let origRevokeObjectURL;
let clickSpy;

beforeEach(() => {
  capturedBlobs = [];
  h.fetchAllAudit.mockReset();
  h.enqueueSnackbar.mockReset();
  h.page = {
    data: {
      pages: [
        {
          data: {
            total: 2,
            groups: [],
            actors: [],
            entries: [sampleEntry()],
          },
        },
      ],
    },
    isLoading: false,
    isError: false,
    isSuccess: true,
    isFetching: false,
    hasNextPage: false,
    isFetchingNextPage: false,
    refetch: vi.fn(),
    fetchNextPage: vi.fn(),
  };
  origCreateObjectURL = URL.createObjectURL;
  origRevokeObjectURL = URL.revokeObjectURL;
  URL.createObjectURL = vi.fn((blob) => {
    capturedBlobs.push(blob);
    return "blob:audit-test";
  });
  URL.revokeObjectURL = vi.fn();
  clickSpy = vi
    .spyOn(HTMLAnchorElement.prototype, "click")
    .mockImplementation(() => {});
});

afterEach(() => {
  cleanup();
  URL.createObjectURL = origCreateObjectURL;
  URL.revokeObjectURL = origRevokeObjectURL;
  clickSpy?.mockRestore();
});

describe("AuditDrawer Export CSV (OME-1854)", () => {
  it("writes nine labelled headers, JSON before/after, quoted fields, and neutralizes formula cells in the downloaded Blob", async () => {
    h.fetchAllAudit.mockResolvedValueOnce([
      sampleEntry({ id: "e1", note: "=1+1" }),
      sampleEntry({ id: "e2", note: "@SUM(A1:A2)" }),
    ]);

    render(
      <AuditLogPanel scope="dataset:d1" title="Support agent - golden set" />,
    );
    fireEvent.click(screen.getByTestId("audit-export-csv"));

    await waitFor(() => expect(capturedBlobs).toHaveLength(1));
    const text = await readBlobText(capturedBlobs[0]);
    const lines = text.trim().split("\r\n");

    expect(lines[0]).toBe(
      "When,Person,Action,Where,What,Summary,Before,After,Note",
    );
    expect(text).not.toContain("[object Object]");
    expect(lines).toHaveLength(3);
    expect(lines[1]).toContain("Maya Chen,changed access");
    expect(lines[1]).toContain('"Support agent, ""golden"" set"');
    expect(lines[1]).toContain('"{""level"":""view""}","{""level"":""edit""}"');
    expect(lines[1]).toContain("'=1+1");
    expect(lines[2]).toContain("'@SUM(A1:A2)");

    expect(h.enqueueSnackbar).toHaveBeenCalledWith(
      "Saved audit-log-support-agent-golden-set.csv · 2 entries",
      { variant: "success" },
    );
  });

  it("does not write a file or report success when zero entries are returned", async () => {
    h.fetchAllAudit.mockResolvedValueOnce([]);

    render(
      <AuditLogPanel scope="dataset:d1" title="Support agent - golden set" />,
    );
    fireEvent.click(screen.getByTestId("audit-export-csv"));

    await waitFor(() =>
      expect(h.enqueueSnackbar).toHaveBeenCalledWith(
        "No audit entries to export.",
        { variant: "info" },
      ),
    );
    expect(capturedBlobs).toHaveLength(0);
    expect(h.enqueueSnackbar).not.toHaveBeenCalledWith(
      expect.stringContaining("Saved"),
      expect.anything(),
    );
  });

  it("does not report success when fetchAllAudit fails", async () => {
    h.fetchAllAudit.mockRejectedValueOnce(new Error("boom"));

    render(
      <AuditLogPanel scope="dataset:d1" title="Support agent - golden set" />,
    );
    fireEvent.click(screen.getByTestId("audit-export-csv"));

    await waitFor(() =>
      expect(h.enqueueSnackbar).toHaveBeenCalledWith(
        "Couldn't read the audit log. Try again.",
        { variant: "error" },
      ),
    );
    expect(capturedBlobs).toHaveLength(0);
  });
});

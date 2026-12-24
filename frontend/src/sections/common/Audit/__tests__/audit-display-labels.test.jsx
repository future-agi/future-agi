import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";

const h = vi.hoisted(() => ({
  page: null,
}));

vi.mock("src/api/develop/dataset-access", () => ({
  isAuditLogConfigured: () => true,
  useAuditInfinite: () => h.page,
  fetchAllAudit: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));

const { AuditLogPanel } = await import("../AuditDrawer");

beforeEach(() => {
  h.page = {
    data: {
      pages: [
        {
          data: {
            total: 2,
            groups: [],
            actors: [],
            entries: [
              {
                id: "ws-evt-1",
                at: "2026-12-20T10:00:00.000Z",
                action: "workspace_member.removed",
                action_label: "removed a workspace member",
                actor: { id: "u1", name: "Maya Chen" },
                scope: { kind: "workspace", id: "ws-1", name: "Core" },
                summary: "removed a workspace member",
                diff: [
                  { field: "ws level", before: "8", after: "3" },
                  { field: "is active", before: "true", after: "false" },
                  { field: "updated fields", before: "—", after: "role" },
                ],
              },
              {
                id: "ws-evt-2",
                at: "2026-12-20T09:00:00.000Z",
                action: "member.removed",
                action_label: null,
                actor: { id: "u2", name: "Alex" },
                scope: { kind: "workspace", id: "ws-1", name: "Core" },
                summary: "",
                diff: [],
              },
            ],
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
});

afterEach(() => {
  cleanup();
});

describe("AuditLogPanel workspace display labels", () => {
  it("formats raw field names, hides raw event codes, and avoids duplicate summary text", () => {
    render(<AuditLogPanel scope="workspace:ws-1" title="Core" />);

    const entries = screen.getAllByTestId("audit-entry");
    expect(entries[0]).toHaveTextContent("Maya Chen removed a workspace member");
    expect(entries[0]).not.toHaveTextContent(
      "removed a workspace member · removed a workspace member",
    );
    expect(entries[1]).toHaveTextContent("Alex removed organization member");
    expect(entries[1]).not.toHaveTextContent("member.removed");

    fireEvent.click(entries[0].querySelector("[role='button']"));
    const diff = screen.getByTestId("audit-diff");
    expect(diff).toHaveTextContent("Workspace role");
    expect(diff).toHaveTextContent("Status");
    expect(diff).toHaveTextContent("Updated fields");
    expect(diff).not.toHaveTextContent("ws level");
    expect(diff).not.toHaveTextContent("is active");
  });
});

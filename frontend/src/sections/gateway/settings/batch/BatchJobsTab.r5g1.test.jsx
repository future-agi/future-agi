import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, within, fireEvent } from "src/utils/test-utils";

const state = vi.hoisted(() => ({ canEdit: true }));

vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: state.canEdit }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-1" }),
}));

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import BatchJobsTab from "./BatchJobsTab";

const view = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <BatchJobsTab gatewayId="gateway-1" config={{ batch: {} }} />
    </QueryClientProvider>,
  );

const KEY = JSON.stringify(["org-1", "gateway-1"]);

describe("Batch jobs R5 G1", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    window.history.replaceState(
      {},
      "",
      "/dashboard/gateway/settings?tab=batch-jobs",
    );
  });

  it("puts the submit action in the empty tile and hides the header duplicate", () => {
    view();
    const buttons = screen.getAllByRole("button", { name: "Submit batch job" });
    expect(buttons).toHaveLength(1);
    fireEvent.click(buttons[0]);
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("shows no action in the empty tile for a non-editor", () => {
    state.canEdit = false;
    view();
    expect(
      screen.queryByRole("button", { name: "Submit batch job" }),
    ).toBeNull();
    state.canEdit = true;
  });

  it("labels a tracked job by its submission and keeps the id behind Copy reference", () => {
    window.sessionStorage.setItem(
      `gateway-batch-jobs:${KEY}`,
      JSON.stringify([
        {
          batch_id: "batch_secretid123",
          total: 120,
          submittedAt: "2026-11-20T10:00:00Z",
        },
      ]),
    );
    view();
    const table = screen.getByRole("table");
    expect(table.textContent).not.toContain("batch_secretid123");
    expect(table.textContent).toMatch(/Submitted .*120 requests/);
    expect(
      within(table).getByRole("button", { name: "Copy reference" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Submit batch job" }),
    ).toBeInTheDocument();
  });
});

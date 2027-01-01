import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";

const mocks = vi.hoisted(() => ({
  trackPostHogEvent: vi.fn(() => true),
}));

vi.mock("src/utils/PostHog/posthog", async (importOriginal) => ({
  ...(await importOriginal()),
  trackPostHogEvent: mocks.trackPostHogEvent,
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org_test_123" }),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws_test_456" }),
}));

import { Events } from "src/utils/Mixpanel/EventNames";

import {
  MultiRegionBanner,
  SandboxRegionSelector,
} from "../components/SandboxRegionSelector";
import CreateSandboxDrawer from "../create/CreateSandboxDrawer";
import {
  detectActiveRegionId,
  getSandboxRegions,
} from "../lib/regions";
import { CAPS_V2, fakeApi, renderSandboxes, sandboxView } from "./helpers";

describe("Multi-region sandboxes (Coming soon + PostHog access request)", () => {
  beforeEach(() => {
    mocks.trackPostHogEvent.mockClear();
    globalThis.localStorage?.clear();
  });

  it("detects the active region from hostname and marks all others coming_soon", () => {
    expect(detectActiveRegionId("app.futureagi.com")).toBe("us-east");
    expect(detectActiveRegionId("dev.futureagi.com")).toBe("us-east");
    expect(detectActiveRegionId("eu.futureagi.com")).toBe("eu-central");

    const euRegions = getSandboxRegions("eu.futureagi.com");
    expect(euRegions.find((r) => r.id === "eu-central")?.status).toBe("active");
    expect(euRegions.find((r) => r.id === "us-east")?.status).toBe(
      "coming_soon",
    );
    expect(
      euRegions.filter((r) => r.status === "active").length,
    ).toBe(1);
  });

  it("opens the dialog preselected for a clicked Coming soon region and tracks open + submit in PostHog", async () => {
    renderSandboxes(<SandboxRegionSelector surface="create_drawer" />);

    expect(screen.getByTestId("region-card-us-east")).toHaveTextContent(
      "Active",
    );
    expect(screen.getByTestId("region-card-ap-south")).toHaveTextContent(
      "Coming soon",
    );

    fireEvent.click(screen.getByTestId("region-card-ap-south"));

    const dialog = await screen.findByTestId("multi-region-request-dialog");
    expect(mocks.trackPostHogEvent).toHaveBeenCalledWith(
      Events.sandboxMultiRegionRequestOpened,
      expect.objectContaining({
        surface: "create_drawer",
        current_region: "us-east",
        preselected_region: "ap-south",
        organization_id: "org_test_123",
        workspace_id: "ws_test_456",
      }),
    );

    const mumbaiChip = within(dialog).getByTestId(
      "region-request-chip-ap-south",
    );
    expect(mumbaiChip).toHaveAttribute("aria-pressed", "true");

    // Add a second region
    fireEvent.click(within(dialog).getByTestId("region-request-chip-byoc"));

    // Fill optional notes
    fireEvent.change(within(dialog).getByTestId("multi-region-notes"), {
      target: { value: "Need <30ms latency from Mumbai VPC" },
    });

    fireEvent.click(within(dialog).getByTestId("multi-region-submit"));

    expect(
      await within(dialog).findByTestId("multi-region-request-success"),
    ).toBeInTheDocument();

    expect(mocks.trackPostHogEvent).toHaveBeenCalledWith(
      Events.sandboxMultiRegionAccessRequested,
      expect.objectContaining({
        requested_regions: ["ap-south", "byoc"],
        primary_region: "ap-south",
        region_count: 2,
        current_region: "us-east",
        expected_concurrency: "25-100",
        use_case: "ai_coding_agents",
        compliance_notes: "Need <30ms latency from Mumbai VPC",
        has_notes: true,
        surface: "create_drawer",
        organization_id: "org_test_123",
        workspace_id: "ws_test_456",
      }),
    );

    // Requested badges update on cards
    fireEvent.click(within(dialog).getByTestId("multi-region-done"));
    expect(screen.getByTestId("region-card-ap-south")).toHaveTextContent(
      "Requested",
    );
    expect(screen.getByTestId("region-card-byoc")).toHaveTextContent(
      "Requested",
    );
  });

  it("validates that at least one region is selected before submitting", async () => {
    renderSandboxes(<MultiRegionBanner surface="list_page" />);

    fireEvent.click(screen.getByTestId("multi-region-request-btn-list_page"));
    const dialog = await screen.findByTestId("multi-region-request-dialog");

    fireEvent.click(within(dialog).getByTestId("multi-region-submit"));
    expect(
      await within(dialog).findByTestId("multi-region-region-error"),
    ).toHaveTextContent("Select at least one region");
    expect(
      mocks.trackPostHogEvent.mock.calls.filter(
        ([event]) => event === Events.sandboxMultiRegionAccessRequested,
      ),
    ).toHaveLength(0);
  });

  it("keeps POST /workspace/sandboxes payload free of region fields inside CreateSandboxDrawer", async () => {
    const create = vi.fn(async () => ({ sandbox: sandboxView() }));
    const api = fakeApi({ create });

    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={CAPS_V2}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
      { api },
    );

    expect(screen.getByTestId("create-region")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("create-submit"));

    await vi.waitFor(() => {
      expect(create).toHaveBeenCalledTimes(1);
    });
    const sentPayload = create.mock.calls[0][0];
    expect(sentPayload).not.toHaveProperty("region");
    expect(sentPayload).not.toHaveProperty("requested_regions");
  });
});

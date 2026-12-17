import React from "react";
import { fireEvent, screen, within } from "@testing-library/react";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it, vi } from "vitest";

import { render as renderWithTheme } from "src/utils/test-utils";
import {
  DEFAULT_SCALING,
  DEFAULT_TRACING,
} from "src/sections/omega/deployments/lib/scalingTracing";
import ScalingControlsSection from "src/sections/omega/deployments/components/ScalingControlsSection";
import { TracingProjectAndSamplingFields } from "src/sections/omega/deployments/components/ObserveTracingSection";

import {
  CAPS_V2,
  PROVIDER,
  fakeApi,
  renderSandboxes,
} from "./helpers";
import { session } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({
    authenticated: true,
    user: { id: "user-1", organization_role: "Owner" },
    role: null,
  }),
  useSafeAuthContext: () => ({
    authenticated: true,
    user: { id: "user-1", organization_role: "Owner" },
    role: null,
  }),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-a",
    currentWorkspaceDisplayName: "Acme Labs",
    currentWorkspaceName: "acme-labs",
    currentWorkspaceRole: "Owner",
  }),
}));

vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: SandboxesListPage } = await import("../SandboxesListPage");
const { default: ImageRegistryView } = await import(
  "../images/ImageRegistryView"
);

describe("Omega sandboxes & deployments design-system selection controls", () => {
  it("renders Sandboxes surface switcher as SegmentedTabs with tab roles and no contained buttons", async () => {
    const api = fakeApi({
      list: vi.fn(async () => ({
        sandboxes: [],
        caps: CAPS_V2,
        provider: PROVIDER,
      })),
      listImages: vi.fn(async () => []),
    });

    renderSandboxes(<SandboxesListPage />, { api });
    await screen.findByTestId("sandboxes-empty");

    const switcher = screen.getByTestId("sandboxes-surface-switch");
    expect(within(switcher).getAllByRole("tab")).toHaveLength(2);
    expect(switcher.querySelectorAll(".MuiButton-contained")).toHaveLength(0);

    const fleetTab = screen.getByTestId("surface-tab-fleet");
    const imagesTab = screen.getByTestId("surface-tab-images");
    expect(fleetTab).toHaveAttribute("aria-selected", "true");
    expect(imagesTab).toHaveAttribute("aria-selected", "false");

    fireEvent.click(imagesTab);
    expect(await screen.findByTestId("sandbox-image-registry")).toBeInTheDocument();
    expect(imagesTab).toHaveAttribute("aria-selected", "true");
  });

  it("renders ImageRegistryView format switch as SegmentedTabs with tab roles", async () => {
    const api = fakeApi({
      listImages: vi.fn(async () => [
        {
          id: "img_1",
          name: "base-image",
          tag: "v1",
          status: "ready",
          dockerfile: "FROM alpine:3.20",
        },
      ]),
    });

    renderSandboxes(
      <ImageRegistryView
        caps={CAPS_V2}
        onLaunchWithImage={vi.fn()}
      />,
      { api },
    );

    const formatTablist = await screen.findByRole("tablist", {
      name: "Image snippet format",
    });
    expect(formatTablist.querySelectorAll(".MuiButton-contained")).toHaveLength(0);
    const dockerfileTab = within(formatTablist).getByRole("tab", {
      name: "Dockerfile",
    });
    expect(dockerfileTab).toHaveAttribute("aria-selected", "true");
  });

  it("uses exclusive ToggleButtonGroup for ScalingControlsSection replica modes", () => {
    const onChange = vi.fn();
    renderWithTheme(
      <ScalingControlsSection
        value={{ ...DEFAULT_SCALING, minReplicas: 0, maxReplicas: 4 }}
        onChange={onChange}
      />,
    );

    const group = screen.getByRole("group", { name: "Minimum replica mode" });
    expect(group.querySelectorAll(".MuiButton-contained")).toHaveLength(0);

    const zeroBtn = screen.getByTestId("scaling-mode-zero");
    const warmBtn = screen.getByTestId("scaling-mode-warm");
    expect(zeroBtn).toHaveAttribute("aria-pressed", "true");
    expect(warmBtn).toHaveAttribute("aria-pressed", "false");

    fireEvent.click(zeroBtn);
    expect(onChange).not.toHaveBeenCalled();

    fireEvent.click(warmBtn);
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({ minReplicas: 1, maxReplicas: 4 }),
    );
  });

  it("uses exclusive ToggleButtonGroup for ObserveTracingSection sampling rates", () => {
    const onChange = vi.fn();
    renderWithTheme(
      <TracingProjectAndSamplingFields
        value={{ ...DEFAULT_TRACING, enabled: true, projectId: "proj-1", sampleRate: 1 }}
        onChange={onChange}
        projectsOverride={[{ id: "proj-1", name: "Default Observe" }]}
      />,
    );

    const group = screen.getByRole("group", { name: "Tracing sampling rate" });
    expect(group.querySelectorAll(".MuiButton-contained")).toHaveLength(0);

    const fullBtn = screen.getByTestId("tracing-sample-100%");
    const halfBtn = screen.getByTestId("tracing-sample-10%");
    expect(fullBtn).toHaveAttribute("aria-pressed", "true");
    expect(halfBtn).toHaveAttribute("aria-pressed", "false");

    fireEvent.click(fullBtn);
    expect(onChange).not.toHaveBeenCalled();

    fireEvent.click(halfBtn);
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({ sampleRate: 0.1 }),
    );
  });

  it("uses integer on-scale monospace font sizes across updated viewer panels", () => {
    const files = [
      "src/sections/omega/deployments/detail/DeploymentLiveWorkspace.jsx",
      "src/sections/omega/sandboxes/detail/FileViewer.jsx",
      "src/sections/omega/sandboxes/detail/RunOutput.jsx",
      "src/sections/omega/sandboxes/components/SandboxSdkModal.jsx",
    ];
    for (const rel of files) {
      const src = readFileSync(resolve(dirname(fileURLToPath(import.meta.url)), "../../../..", rel.replace(/^src\//, "")), "utf8");
      expect(src).not.toMatch(/fontSize\s*:\s*\d+\.5\b/);
    }
  });
});

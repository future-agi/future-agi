import React from "react";
import { describe, expect, it, vi, afterEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";

import { SandboxesApiProvider } from "../api/SandboxesApiContext";
import LiveResizePanel from "../detail/LiveResizePanel";
import { SANDBOX_GPU_TIERS } from "../../../settings/PricingV3/hostedSandboxPricing";

describe("Wave-2/Wave-4 LiveResizePanel authenticated API wiring & GPU pricing", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("reads A10G hourly rate from hostedSandboxPricing without contradicting pricing catalog", () => {
    const a10g = SANDBOX_GPU_TIERS.find((t) => t.id === "a10g");
    expect(a10g).toBeDefined();
    expect(a10g.usdPerGpuHour).toBeGreaterThan(0);
  });

  it("includes active GPU rate in currentHourly delta and calls authenticated api.resize (never raw fetch)", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    const resize = vi.fn().mockResolvedValue({
      sandbox: { limits: { cpus: 2, memoryMb: 4096 }, gpu: "A10G" },
    });

    const gpuSandbox = {
      id: "sbx_gpu_a10g_01",
      name: "gpu-worker",
      computeTier: "performance",
      state: "active",
      gpu: "A10G",
      limits: { cpus: 2, memoryMb: 4096 },
    };

    render(
      <SandboxesApiProvider api={{ resize }}>
        <LiveResizePanel sandbox={gpuSandbox} />
      </SandboxesApiProvider>,
    );

    const a10gRate = SANDBOX_GPU_TIERS.find((t) => t.id === "a10g")?.usdPerGpuHour ?? 0.92;
    const expectedHourly = (0.017 + a10gRate).toFixed(4);
    expect(
      screen.getByText(new RegExp(`\\$${expectedHourly}/h \\(Unchanged\\)`)),
    ).toBeTruthy();

    fireEvent.mouseDown(screen.getByLabelText("Memory"));
    fireEvent.click(screen.getByRole("option", { name: "8 GiB" }));
    fireEvent.click(screen.getByTestId("resize-apply-button"));

    // Only what was picked: an unchanged gpu would make the server refuse it.
    await waitFor(() => {
      expect(resize).toHaveBeenCalledWith("sbx_gpu_a10g_01", {
        memoryMb: 8192,
      });
    });
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(await screen.findByTestId("resize-receipt")).toBeTruthy();
  });
});

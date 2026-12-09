import React from "react";
import { describe, expect, it, vi, afterEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";

import LiveResizePanel from "../detail/LiveResizePanel";
import { SANDBOX_GPU_TIERS } from "../../../settings/PricingV3/hostedSandboxPricing";

describe("Wave-2 Billing P1-01 & P2-04: A10G $0.95/hr canonical rate & LiveResizePanel wiring", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("uses canonical A10G $0.95/hr ($0.000263889/s) rate in hostedSandboxPricing", () => {
    const a10g = SANDBOX_GPU_TIERS.find((t) => t.id === "a10g");
    expect(a10g).toBeDefined();
    expect(a10g.usdPerGpuHour).toBe(0.95);
    expect(a10g.perSecondDisplay).toBe("$0.000263889 / GPU-s");
  });

  it("includes active GPU rate in currentHourly delta and calls POST /workspace/sandboxes/:id/resize", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ status: "ok" }),
    });

    const gpuSandbox = {
      id: "sbx_gpu_a10g_01",
      name: "gpu-worker",
      state: "active",
      gpu: "A10G",
      limits: { cpus: 2, memoryMb: 4096 },
    };

    render(<LiveResizePanel sandbox={gpuSandbox} />);

    // Initial state on an A10G sandbox must show Unchanged (not Upscale!) and 2*0.048 + 4*0.015 + 0.95 = $1.106/h.
    expect(screen.getByText(/\$1\.106\/h \(Unchanged\)/)).toBeTruthy();

    fireEvent.click(screen.getByTestId("resize-apply-button"));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        "/workspace/sandboxes/sbx_gpu_a10g_01/resize",
        expect.objectContaining({
          method: "POST",
          body: JSON.stringify({ cpu: 2, memoryMb: 4096, gpu: "A10G" }),
        }),
      );
    });
    expect(await screen.findByTestId("resize-receipt")).toBeTruthy();
  });
});

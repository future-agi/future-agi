import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";

import SandboxInstrumentStrip from "../components/SandboxInstrumentStrip";
import ImageRegistryView from "../images/ImageRegistryView";
import LiveResizePanel from "../detail/LiveResizePanel";
import AuthProxyPanel from "../detail/AuthProxyPanel";
import LivePreviewPanel from "../detail/LivePreviewPanel";
import CodeInterpreterPanel from "../detail/CodeInterpreterPanel";
import SnapshotTimelineSpine from "../detail/SnapshotTimelineSpine";

describe("Future AGI Sandboxes distinctive UI surfaces", () => {
  const sampleSandbox = {
    id: "sbx_000000000000000000000042",
    name: "ml-workbench",
    state: "active",
    limits: { cpus: 2, memoryMb: 4096, pidsLimit: 256 },
  };

  it("renders SandboxInstrumentStrip with warm pool gauges and instant claim", () => {
    const onClaim = vi.fn();
    render(
      <SandboxInstrumentStrip
        sandboxes={[sampleSandbox]}
        onInstantClaim={onClaim}
        canCreate
      />,
    );
    expect(screen.getByTestId("sandbox-instrument-strip")).toBeTruthy();
    expect(screen.getByText(/~81 ms p50 claim/)).toBeTruthy();
    expect(screen.getByText(/\$0\.048\/vCPU-h/)).toBeTruthy();
    fireEvent.click(screen.getByTestId("instant-claim-python-ml"));
    expect(onClaim).toHaveBeenCalledWith("python-ml");
  });

  it("renders ImageRegistryView with 6 frontier templates and builds custom workspace image", () => {
    render(<ImageRegistryView onLaunchWithImage={vi.fn()} />);
    expect(screen.getByTestId("sandbox-image-registry")).toBeTruthy();
    expect(screen.getByTestId("image-row-python-ml")).toBeTruthy();
    expect(screen.getByTestId("image-row-gpu-cuda")).toBeTruthy();

    fireEvent.click(screen.getByTestId("toggle-image-builder"));
    fireEvent.change(screen.getByTestId("image-build-name"), {
      target: { value: "custom-agent-py" },
    });
    fireEvent.click(screen.getByTestId("image-build-submit"));
    expect(screen.getAllByText(/custom-agent-py:v1/).length).toBeGreaterThan(0);
  });

  it("renders LiveResizePanel, AuthProxyPanel, LivePreviewPanel, CodeInterpreterPanel, and SnapshotTimelineSpine", async () => {
    const onResize = vi.fn().mockResolvedValue({ ok: true });
    render(
      <>
        <LiveResizePanel sandbox={sampleSandbox} onResize={onResize} />
        <AuthProxyPanel sandbox={sampleSandbox} />
        <LivePreviewPanel sandbox={sampleSandbox} />
        <CodeInterpreterPanel sandbox={sampleSandbox} />
        <SnapshotTimelineSpine snapshots={[]} sandboxName={sampleSandbox.name} />
      </>,
    );
    // Live vertical resize
    expect(screen.getByTestId("sandbox-live-resize")).toBeTruthy();
    fireEvent.click(screen.getByTestId("resize-apply-button"));
    expect(onResize).toHaveBeenCalledWith({ cpu: 2, memoryMb: 4096, gpu: null });
    expect(await screen.findByTestId("resize-receipt")).toBeTruthy();

    // Auth proxy & preview & code interpreter & timeline spine
    expect(screen.getByTestId("sandbox-auth-proxy")).toBeTruthy();
    expect(screen.getByTestId("sandbox-live-preview")).toBeTruthy();
    expect(screen.getByTestId("live-preview-url").textContent).toContain("https://5173-");
    fireEvent.click(screen.getByTestId("preview-port-8000"));
    expect(screen.getByTestId("live-preview-url").textContent).toContain("https://8000-");

    fireEvent.click(screen.getByTestId("code-interpreter-run"));
    expect(screen.getByText(/Executed/)).toBeTruthy();
    expect(screen.getByTestId("snapshot-timeline-spine")).toBeTruthy();
  });
});

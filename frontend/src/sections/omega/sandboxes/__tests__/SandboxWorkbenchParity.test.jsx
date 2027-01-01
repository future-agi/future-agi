import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { SandboxesApiProvider } from "../api/SandboxesApiContext";
import ImageRegistryView from "../images/ImageRegistryView";
import LiveResizePanel from "../detail/LiveResizePanel";
import AuthProxyPanel from "../detail/AuthProxyPanel";
import LivePreviewPanel from "../detail/LivePreviewPanel";
import CodeInterpreterPanel from "../detail/CodeInterpreterPanel";
import SnapshotTimelineSpine from "../detail/SnapshotTimelineSpine";

describe("Future AGI Sandboxes real API-wired UI surfaces (no client-side mockups)", () => {
  const sampleSandbox = {
    id: "sbx_000000000000000000000042",
    name: "ml-workbench",
    state: "active",
    limits: { cpus: 2, memoryMb: 4096, pidsLimit: 256 },
    services: [{ id: "svc-web", name: "Vite Dev", port: 5173 }],
  };

  it("loads ImageRegistryView from api.listImages and builds via api.buildImage without fake frontier seeds", async () => {
    const api = {
      listImages: vi.fn().mockResolvedValue([
        {
          id: "img_real_1",
          name: "python-agent",
          tag: "v1",
          status: "ready",
          contentDigest: "sha256:realdigest1234567890",
          dockerfile: "FROM python:3.12-slim",
          warmPoolReady: 1,
          warmPoolTarget: 2,
        },
      ]),
      buildImage: vi.fn().mockResolvedValue({
        image: {
          id: "img_real_2",
          name: "custom-agent-py",
          tag: "v1",
          status: "building",
          dockerfile: "FROM python:3.12-slim",
        },
      }),
      setImageWarmPool: vi.fn().mockResolvedValue({ warmPoolTarget: 3 }),
    };

    render(
      <SandboxesApiProvider api={api}>
        <ImageRegistryView onLaunchWithImage={vi.fn()} />
      </SandboxesApiProvider>,
    );

    expect(screen.getByTestId("sandbox-image-registry")).toBeTruthy();
    expect(await screen.findAllByText(/python-agent:v1/)).toBeTruthy();
    expect(api.listImages).toHaveBeenCalledTimes(1);
    // Must not render fabricated frontier mock images
    expect(screen.queryByText(/gpu-cuda/)).toBeNull();

    fireEvent.click(screen.getByTestId("toggle-image-builder"));
    fireEvent.change(screen.getByTestId("builder-image-name"), {
      target: { value: "custom-agent-py" },
    });
    fireEvent.click(screen.getByTestId("builder-submit"));

    await waitFor(() => {
      expect(api.buildImage).toHaveBeenCalledWith(
        expect.objectContaining({ name: "custom-agent-py", tag: "v1" }),
      );
    });
    expect(await screen.findAllByText(/custom-agent-py:v1/)).toBeTruthy();
  });

  it("wires LiveResizePanel, AuthProxyPanel, LivePreviewPanel, and CodeInterpreterPanel to real API methods", async () => {
    const api = {
      resize: vi.fn().mockResolvedValue({
        sandbox: { limits: { cpus: 2, memoryMb: 4096 }, gpu: null },
      }),
      getAuthProxy: vi.fn().mockResolvedValue([]),
      updateAuthProxy: vi.fn().mockResolvedValue([]),
      mintPreviewToken: vi.fn().mockResolvedValue({
        url: "https://signed-token.preview.example.test/5173",
      }),
      runCode: vi.fn().mockResolvedValue({
        stdout: "python 3.12.7\n",
        stderr: "",
        exitCode: 0,
        durationMs: 42,
      }),
    };

    render(
      <QueryClientProvider client={new QueryClient()}>
        <SandboxesApiProvider api={api}>
          <LiveResizePanel sandbox={sampleSandbox} />
          <AuthProxyPanel sandbox={sampleSandbox} />
          <LivePreviewPanel sandbox={sampleSandbox} />
          <CodeInterpreterPanel sandbox={sampleSandbox} />
          <SnapshotTimelineSpine snapshots={[]} sandboxName={sampleSandbox.name} />
        </SandboxesApiProvider>
      </QueryClientProvider>,
    );

    // Live vertical resize calls authenticated api.resize (never raw fetch)
    // and omits gpu when CPU-only (EE returns 501 if gpu: null is sent).
    fireEvent.mouseDown(screen.getByLabelText("Memory"));
    fireEvent.click(screen.getByRole("option", { name: "8 GiB" }));
    fireEvent.click(screen.getByTestId("resize-apply-button"));
    await waitFor(() => {
      expect(api.resize).toHaveBeenCalledWith(sampleSandbox.id, {
        memoryMb: 8192,
      });
    });
    expect(await screen.findByTestId("resize-receipt")).toBeTruthy();

    // Auth proxy loads from server (no pre-seeded fake GITHUB_TOKEN / OPENAI_API_KEY)
    // and surfaces honest in-memory enforcement status.
    expect(await screen.findByTestId("auth-proxy-empty")).toBeTruthy();
    expect(screen.getByTestId("auth-proxy-enforcement-status")).toBeTruthy();
    expect(screen.queryByText(/GITHUB_TOKEN/)).toBeNull();

    // Live preview mints real signed URL from server (no fabricated preview.futureagi.com URL)
    expect(screen.queryByText(/preview\.futureagi\.com/)).toBeNull();
    fireEvent.click(screen.getByTestId("mint-preview-svc-web"));
    expect(
      (await screen.findByTestId("live-preview-url")).textContent,
    ).toBe("https://signed-token.preview.example.test/5173");
    // Session replay keeps only an empty box for the signed link.
    expect(
      screen
        .getByTestId("live-preview-url")
        .closest("[data-sentry-block].ph-no-capture"),
    ).not.toBeNull();

    // Code runner calls api.runCode and shows real stdout (no fake p50=80.50ms)
    expect(screen.queryByText(/p50=80\.50ms/)).toBeNull();
    fireEvent.click(screen.getByTestId("code-interpreter-run"));
    expect(await screen.findByText(/python 3\.12\.7/)).toBeTruthy();
    expect(screen.getByTestId("snapshot-timeline-spine")).toBeTruthy();
  });
});

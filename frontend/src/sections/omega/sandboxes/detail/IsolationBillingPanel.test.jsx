import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import IsolationBillingPanel from "./IsolationBillingPanel";
import { fakeApi, renderSandboxes, sandboxView } from "../__tests__/helpers";

describe("IsolationBillingPanel honesty", () => {
  it("never defaults isolation posture chips or synthesizes browser-clock accrued cost when server sends nothing", () => {
    const api = fakeApi();
    const sandbox = sandboxView({
      state: "active",
      createdAt: new Date(Date.now() - 3_600_000).toISOString(),
    });
    renderSandboxes(<IsolationBillingPanel sandbox={sandbox} />, { api });

    expect(screen.getByTestId("isolation-not-reported")).toHaveTextContent(
      "Not reported by the runtime.",
    );
    expect(screen.queryByText(/Seccomp:/i)).toBeNull();
    expect(screen.queryByText(/NoNewPrivs/i)).toBeNull();
    expect(screen.queryByText(/CapDrop/i)).toBeNull();

    expect(screen.getByTestId("sandbox-accrued-cost")).toHaveTextContent("—");
    expect(screen.queryByText(/Metering live/i)).toBeNull();
    expect(screen.queryByText(/Save .* vs Modal/i)).toBeNull();
    expect(
      screen.getByText("Metering reported by billing"),
    ).toBeInTheDocument();
  });

  it("renders server-reported isolation claims and server-reported accrued spend when provided", () => {
    const api = fakeApi();
    const sandbox = sandboxView({
      state: "active",
      billing: { accruedUsd: 0.42 },
    });
    const provider = {
      isolation: {
        runtime: "runsc (gVisor)",
        noNewPrivileges: true,
        seccomp: "2",
        capDrop: "all",
        readOnlyRootfs: true,
        workspaceMount: "/workspace",
        network: "none",
      },
    };
    renderSandboxes(
      <IsolationBillingPanel sandbox={sandbox} provider={provider} />,
      { api },
    );

    expect(screen.queryByTestId("isolation-not-reported")).toBeNull();
    expect(screen.getByText("Runtime: runsc (gVisor)")).toBeInTheDocument();
    expect(screen.getByText("Seccomp: 2 · NoNewPrivs: 1")).toBeInTheDocument();
    expect(screen.getByText("CapDrop: ALL")).toBeInTheDocument();
    expect(
      screen.getByText("Read-only rootfs (/workspace rw)"),
    ).toBeInTheDocument();
    expect(screen.getByText("Network: loopback only")).toBeInTheDocument();
    expect(screen.getByTestId("sandbox-accrued-cost")).toHaveTextContent(
      "$0.420",
    );
  });

  it("shows the no-disk-limit notice when metrics report diskEnforced is false", async () => {
    const api = fakeApi({
      metrics: vi.fn().mockResolvedValue({
        cpu: { usedPercent: 12.5, limitCpus: 2 },
        memory: { usedBytes: 512 * 1024 * 1024, limitBytes: 2048 * 1024 * 1024 },
        disk: null,
        diskEnforced: false,
      }),
    });
    const sandbox = sandboxView({ state: "active" });
    renderSandboxes(<IsolationBillingPanel sandbox={sandbox} />, { api });

    expect(
      await screen.findByTestId("metrics-disk-not-enforced"),
    ).toHaveTextContent("No disk limit on this server; shares host disk");
    expect(screen.queryByTestId("metrics-disk")).toBeNull();
  });

  it("renders the workspace disk bar when diskEnforced is true and disk bounds are reported", async () => {
    const api = fakeApi({
      metrics: vi.fn().mockResolvedValue({
        cpu: { usedPercent: 8.0, limitCpus: 2 },
        memory: { usedBytes: 256 * 1024 * 1024, limitBytes: 2048 * 1024 * 1024 },
        disk: { usedBytes: 1024 * 1024 * 1024, limitBytes: 10 * 1024 * 1024 * 1024 },
        diskEnforced: true,
      }),
    });
    const sandbox = sandboxView({ state: "active" });
    renderSandboxes(<IsolationBillingPanel sandbox={sandbox} />, { api });

    expect(await screen.findByTestId("metrics-disk")).toBeInTheDocument();
    expect(screen.queryByTestId("metrics-disk-not-enforced")).toBeNull();
    expect(
      screen.queryByText("No disk limit on this server; shares host disk"),
    ).toBeNull();
  });
});

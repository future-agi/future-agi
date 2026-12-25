import React from "react";
import { describe, expect, it, vi } from "vitest";
import { act, screen, waitFor } from "@testing-library/react";

import { OmegaError } from "src/sections/omega/shared/omegaStates";

import IsolationBillingPanel from "./IsolationBillingPanel";
import { fakeApi, renderSandboxes, sandboxView } from "../__tests__/helpers";

describe("IsolationBillingPanel honesty", () => {
  it("never defaults isolation posture chips, and shows no cost, which the server never says", () => {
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

    const use = screen.getByTestId("overview-billing-metrics");
    expect(use).toHaveTextContent("CPU, memory and disk");
    expect(use.textContent).not.toMatch(/spend|billing|metering|\$|—/i);
    expect(screen.queryByText(/Save .* vs Modal/i)).toBeNull();
  });

  it("renders server-reported isolation claims when provided", () => {
    const api = fakeApi();
    const sandbox = sandboxView({ state: "active" });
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
  });

  const refusal = (status, message) =>
    new OmegaError({ state: "error", status, code: "conflict", message });
  const READING = {
    cpu: { usedPercent: 91, limitCpus: 1 },
    memory: { usedBytes: 64 * 1024 * 1024, limitBytes: 512 * 1024 * 1024 },
    disk: null,
    diskEnforced: false,
  };
  /** One good reading, then whatever `next` gives. */
  async function readTwice(next) {
    const metrics = vi.fn().mockResolvedValueOnce(READING);
    const { queryClient } = renderSandboxes(
      <IsolationBillingPanel sandbox={sandboxView({ state: "active" })} />,
      { api: fakeApi({ metrics }) },
    );
    expect(await screen.findByTestId("metrics-cpu")).toHaveTextContent("91.0%");
    metrics.mockImplementation(next);
    await act(() => queryClient.refetchQueries());
    await waitFor(() => expect(metrics).toHaveBeenCalledTimes(2));
  }

  it("says that the sandbox has nothing running now, instead of its last use", async () => {
    const why =
      "This sandbox's container is not running right now, so it has no CPU or memory use to read.";
    await readTwice(async () => {
      throw refusal(409, why);
    });
    expect(
      await screen.findByTestId("metrics-unavailable-note"),
    ).toHaveTextContent(why);
    expect(screen.queryByTestId("metrics-cpu")).toBeNull();
  });

  it("says how old the numbers are when a later reading fails", async () => {
    await readTwice(async () => {
      throw refusal(503, "busy");
    });
    expect(await screen.findByTestId("metrics-old-note")).toHaveTextContent(
      /could not be read just now\. These are the numbers of .*\d:\d\d/,
    );
    expect(screen.getByTestId("metrics-cpu")).toHaveTextContent("91.0%");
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

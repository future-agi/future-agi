import React from "react";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { onlineManager } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";

import OverviewTab from "../detail/OverviewTab";
import { CAPS_V2, fakeApi, renderSandboxes, sandboxView } from "./helpers";

const NOT_HERE =
  "Services and preview links are not available for sandboxes on this deployment. You can still run commands in the sandbox.";
const failing = (message, fields) =>
  vi.fn(async () => {
    throw Object.assign(new Error(message), fields);
  });
const show = (services, sandbox = sandboxView()) => {
  renderSandboxes(<OverviewTab sandbox={sandbox} caps={CAPS_V2} />, {
    api: fakeApi({ services }),
  });
  return services;
};
const WEB = {
  id: "web",
  status: "running",
  ports: [{ containerPort: 8000, protocol: "http" }],
};
const panel = () => screen.getByTestId("overview-ports");

describe("services and preview links of a sandbox", () => {
  it("says at once that this deployment has none", async () => {
    show(
      failing("They are not available on this deployment yet.", {
        status: 503,
        code: "services_unavailable",
      }),
    );
    expect(await screen.findByTestId("ports-unavailable")).toHaveTextContent(
      NOT_HERE,
    );
    expect(panel()).not.toHaveTextContent(/domain|start an http service/i);
    expect(screen.queryByTestId("ports-check-btn")).toBeNull();
    // One panel about previews, not two.
    expect(screen.queryByText("Live HTTPS preview")).toBeNull();
  });

  it.each([
    [500, "internal"],
    [503, "restarting"],
    [403, "forbidden"],
  ])(
    "shows a %s as a failure that can be tried again",
    async (status, code) => {
      const services = show(failing("It broke.", { status, code }));
      expect(await screen.findByTestId("ports-error")).toHaveTextContent(
        "Couldn't read this sandbox's services. It broke.",
      );
      expect(screen.queryByTestId("ports-empty")).toBeNull();
      services.mockImplementation(async () => []);
      fireEvent.click(screen.getByRole("button", { name: "Try again" }));
      expect(await screen.findByTestId("ports-empty")).toBeInTheDocument();
    },
  );

  it("lists running services without a click", async () => {
    show(vi.fn(async () => [WEB]));
    expect(await screen.findByTestId("service-port-row")).toHaveTextContent(
      "http :8000",
    );
  });

  it.each([
    ["a list", [WEB]],
    ["an empty list", []],
  ])("shows a failure that comes after %s", async (_name, first) => {
    const services = show(vi.fn(async () => first));
    fireEvent.click(await screen.findByTestId("ports-check-btn"));
    await waitFor(() => expect(services).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(screen.getByTestId("ports-check-btn")).toBeEnabled(),
    );
    services.mockImplementation(failing("It broke.", { status: 502 }));
    fireEvent.click(screen.getByTestId("ports-check-btn"));
    expect(await screen.findByTestId("ports-error")).toHaveTextContent(
      "Couldn't read this sandbox's services. It broke.",
    );
    expect(screen.queryByTestId("ports-empty")).toBeNull();
    expect(screen.queryAllByTestId("service-port-row")).toHaveLength(
      first.length,
    );
    services.mockImplementation(async () => [WEB]);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(screen.queryByTestId("ports-error")).toBeNull());
    expect(screen.getByTestId("service-port-row")).toBeInTheDocument();
  });

  it("goes on reading after one read that failed, but not where there are none", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const services = show(vi.fn(async () => [WEB]));
      await screen.findByTestId("service-port-row");
      services.mockImplementationOnce(failing("It broke.", { status: 502 }));
      await act(() => vi.advanceTimersByTimeAsync(10_500));
      expect(screen.getByTestId("ports-error")).toBeInTheDocument();
      await act(() => vi.advanceTimersByTimeAsync(10_500));
      expect(screen.queryByTestId("ports-error")).toBeNull();

      services.mockImplementation(
        failing("None.", { status: 503, code: "services_unavailable" }),
      );
      await act(() => vi.advanceTimersByTimeAsync(10_500));
      expect(screen.getByTestId("ports-unavailable")).toBeInTheDocument();
      const asked = services.mock.calls.length;
      await act(() => vi.advanceTimersByTimeAsync(30_000));
      const comeBack = () =>
        act(async () => {
          window.dispatchEvent(new Event("visibilitychange"));
          await vi.advanceTimersByTimeAsync(100);
        });
      await comeBack();
      expect(services).toHaveBeenCalledTimes(asked);

      // It was so for a moment only, and somebody comes back later.
      services.mockImplementation(async () => [WEB]);
      await act(() => vi.advanceTimersByTimeAsync(5 * 60_000));
      expect(services).toHaveBeenCalledTimes(asked);
      await comeBack();
      expect(services).toHaveBeenCalledTimes(asked + 1);
      expect(screen.queryByTestId("ports-unavailable")).toBeNull();
      expect(screen.getByTestId("service-port-row")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("doesn't take a missing connection for an empty list", async () => {
    try {
      onlineManager.setOnline(false);
      const services = show(vi.fn(async () => [WEB]));
      expect(panel()).toHaveTextContent("Your browser has no connection.");
      expect(screen.queryByTestId("ports-empty")).toBeNull();
      expect(services).not.toHaveBeenCalled();
      act(() => onlineManager.setOnline(true));
      expect(await screen.findByTestId("service-port-row")).toBeInTheDocument();
    } finally {
      onlineManager.setOnline(true);
    }
  });

  it("offers Resume in words only where the page has the button", () => {
    show(vi.fn(), sandboxView({ readOnly: true }));
    expect(panel()).not.toHaveTextContent("Resume");
  });

  it("asks nothing while the sandbox sleeps", async () => {
    const services = show(
      vi.fn(async () => []),
      sandboxView({ state: "hibernated" }),
    );
    await waitFor(() => expect(panel()).toHaveTextContent("Resume this"));
    expect(services).not.toHaveBeenCalled();
  });
});

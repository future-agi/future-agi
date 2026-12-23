import React from "react";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import OverviewTab from "../detail/OverviewTab";
import { CAPS_V2, fakeApi, renderSandboxes, sandboxView } from "./helpers";

const NOT_HERE =
  "Services and preview links are not available for sandboxes on this deployment yet. You can still run commands in the sandbox.";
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
const panel = () => screen.getByTestId("overview-ports");

describe("services and preview links of a sandbox", () => {
  it("says at once, in the server's words, that this deployment has none", async () => {
    show(failing(NOT_HERE, { status: 503, code: "services_unavailable" }));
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
    show(
      vi.fn(async () => [
        {
          id: "web",
          status: "running",
          ports: [{ containerPort: 8000, protocol: "http" }],
        },
      ]),
    );
    expect(await screen.findByTestId("service-port-row")).toHaveTextContent(
      "http :8000",
    );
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

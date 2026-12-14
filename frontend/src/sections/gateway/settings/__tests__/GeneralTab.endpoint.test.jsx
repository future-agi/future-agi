// Settings > General shows the gateway Endpoint the Overview shows: the
// confirmed public address, a confirmed self-hosted gateway's reported
// address (said to be as reported), else the placeholder with a note. The
// address the gateway reports stays on the page, with its Copy, under its
// own name, when it is not that Endpoint.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import GeneralTab from "../GeneralTab";
import { PLACEHOLDER_BASE_URL } from "../../utils/snippetBaseUrl";

vi.mock("../../shell/page-status", () => ({
  isGatewayControlHidden: () => true,
}));

const REPORTED = "Address the gateway reports";

const renderTab = (baseUrl, mode) =>
  render(
    <GeneralTab
      gateway={{ name: "default", baseUrl, status: "healthy" }}
      config={{}}
      health={null}
      {...mode}
    />,
  );
const identity = () => screen.getByTestId("gateway-identity");
// The value cell of a label/value row.
const valueOf = (label) =>
  within(identity()).getByText(label, { selector: "dt" }).nextElementSibling;

describe("Settings > General: the Endpoint", () => {
  it("shows a self-hosted gateway's reported loopback address as the Endpoint, as the Overview does", () => {
    renderTab("http://localhost:8090/v1/", {
      hosted: false,
      deploymentModeConfirmed: true,
    });
    const endpoint = valueOf("Endpoint");
    expect(
      within(endpoint).getByText("http://localhost:8090/v1"),
    ).toBeInTheDocument();
    expect(endpoint).not.toHaveTextContent("YOUR_GATEWAY_URL");
    expect(
      within(endpoint).getByText(/^As reported by the gateway\./),
    ).toBeVisible();
    expect(
      within(endpoint).getByRole("button", { name: "Copy endpoint" }),
    ).toBeInTheDocument();
    // Shown once, as the Endpoint: no second row repeats it.
    expect(within(identity()).queryByText(REPORTED)).toBeNull();
  });

  it("shows the placeholder, labelled as one, when the gateway reports no web address", () => {
    renderTab("gateway:8080", {
      hosted: false,
      deploymentModeConfirmed: true,
    });
    const endpoint = valueOf("Endpoint");
    expect(
      within(endpoint).getByText(PLACEHOLDER_BASE_URL),
    ).toBeInTheDocument();
    expect(
      within(endpoint).getByText(/^This is a placeholder\./),
    ).toBeVisible();
    expect(
      within(identity()).queryByRole("button", { name: "Copy endpoint" }),
    ).toBeNull();
  });

  it("shows a confirmed public address once, with Copy, as the Overview does", () => {
    renderTab("https://gateway.example.com/v1/", {
      hosted: false,
      deploymentModeConfirmed: true,
    });
    const endpoint = valueOf("Endpoint");
    expect(
      within(endpoint).getByText("https://gateway.example.com/v1"),
    ).toBeInTheDocument();
    expect(
      within(endpoint).getByRole("button", { name: "Copy endpoint" }),
    ).toBeInTheDocument();
    expect(within(identity()).queryByText(REPORTED)).toBeNull();
  });

  it("shows the placeholder while the deployment mode is not confirmed, with the reported address under its own name", () => {
    renderTab("https://gateway.example.com/v1", {
      deploymentModeConfirmed: false,
    });
    const endpoint = valueOf("Endpoint");
    expect(
      within(endpoint).getByText(PLACEHOLDER_BASE_URL),
    ).toBeInTheDocument();
    expect(endpoint).toHaveTextContent(
      "isn't available from the console right now",
    );
    expect(valueOf(REPORTED)).toHaveTextContent(
      "https://gateway.example.com/v1",
    );
  });
});

describe("Settings > General: the address the browser reaches", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("shows a configured public gateway URL verbatim, without its trailing slash", () => {
    vi.stubGlobal("location", new URL("http://localhost:3100/dashboard"));
    vi.stubGlobal("__FUTURE_AGI_CONFIG__", { AGENTCC_GATEWAY_PORT: "28090" });
    renderTab("https://gateway.example.com/v1/", {
      hosted: false,
      deploymentModeConfirmed: true,
    });
    const endpoint = valueOf("Endpoint");
    expect(
      within(endpoint).getByText("https://gateway.example.com/v1"),
    ).toBeInTheDocument();
    expect(identity()).not.toHaveTextContent(/localhost|28090/);
  });

  it("derives the Endpoint from the page address and the gateway's published port, and leaves out the loopback default", () => {
    vi.stubGlobal(
      "location",
      new URL("http://localhost:3100/dashboard/gateway/settings"),
    );
    vi.stubGlobal("__FUTURE_AGI_CONFIG__", { AGENTCC_GATEWAY_PORT: "28090" });
    renderTab("http://localhost:8090/v1/", {
      hosted: false,
      deploymentModeConfirmed: true,
    });
    const endpoint = valueOf("Endpoint");
    expect(
      within(endpoint).getByText("http://localhost:28090/v1"),
    ).toBeInTheDocument();
    expect(within(endpoint).getByText(/this page's address/)).toBeVisible();
    expect(
      within(endpoint).getByRole("button", { name: "Copy endpoint" }),
    ).toBeInTheDocument();
    expect(within(identity()).queryByText(REPORTED)).toBeNull();
    expect(identity()).not.toHaveTextContent(/:8090\b/);
  });
});

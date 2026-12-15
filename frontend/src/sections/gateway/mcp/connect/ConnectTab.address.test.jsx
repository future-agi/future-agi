import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import ConnectTab from "./ConnectTab";

const state = vi.hoisted(() => ({
  gateway: { baseUrl: "" },
  hosted: false,
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    data: {
      mcp: { enabled: true, virtual_servers: { review: { title: "Review" } } },
    },
  }),
}));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gateway: state.gateway, hosted: state.hosted }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("../components/McpIcon", () => ({ default: () => null }));
vi.mock("../hooks/useMCPReleaseFeatures", () => ({
  useMCPReleaseFeatures: () => ({
    catalog: true,
    credentialVault: true,
    virtualServers: true,
    catalogConnect: true,
  }),
  useMCPReleaseGuard: () => () => {},
}));

const show = () =>
  render(
    <MemoryRouter>
      <ThemeProvider theme={createTheme()}>
        <ConnectTab gatewayId="org-gateway" />
      </ThemeProvider>
    </MemoryRouter>,
  );

beforeEach(() => {
  state.hosted = false;
  vi.stubGlobal(
    "location",
    new URL("http://localhost:3100/dashboard/gateway/mcp?tab=connect"),
  );
  vi.stubGlobal("__FUTURE_AGI_CONFIG__", { AGENTCC_GATEWAY_PORT: "28090" });
});
afterEach(() => {
  vi.unstubAllGlobals();
});

describe("Connect tab gateway address", () => {
  it("keeps the configured public gateway address in the endpoint and setup", () => {
    state.gateway = { baseUrl: "https://org-gateway.example.test/v1" };
    const { container } = show();
    expect(screen.getByLabelText("Client setup").value).toContain(
      "https://org-gateway.example.test/mcp/v/review",
    );
    expect(container.textContent).toContain(
      "https://org-gateway.example.test/mcp/v/review",
    );
    expect(container.textContent).not.toContain("28090");
  });

  it("shows the published-port address instead of the internal one in the setup snippet and endpoint", () => {
    state.gateway = { baseUrl: "http://localhost:8090/v1" };
    const { container } = show();
    expect(screen.getByLabelText("Client setup").value).toContain(
      "http://localhost:28090/mcp/v/review",
    );
    expect(container.textContent).toContain(
      "http://localhost:28090/mcp/v/review",
    );
    expect(container.textContent).not.toContain(":8090");
    expect(screen.getByLabelText("Client setup").value).not.toContain(":8090");
  });

  it("uses the page host with the published port when the console is opened by another host name", () => {
    vi.stubGlobal(
      "location",
      new URL("https://console.example.test/dashboard/gateway/mcp"),
    );
    state.gateway = { baseUrl: "http://localhost:8090/v1" };
    const { container } = show();
    expect(screen.getByLabelText("Client setup").value).toContain(
      "https://console.example.test:28090/mcp/v/review",
    );
    expect(container.textContent).not.toContain(":8090");
  });

  it("copies the reachable endpoint from the endpoint copy button", async () => {
    const writeText = vi.fn().mockResolvedValue();
    vi.stubGlobal("navigator", {
      ...window.navigator,
      clipboard: { writeText },
    });
    state.gateway = { baseUrl: "http://localhost:8090/v1" };
    show();
    fireEvent.click(
      screen.getByRole("button", { name: "Copy Gateway endpoint" }),
    );
    expect(writeText).toHaveBeenCalledTimes(1);
    const copied = writeText.mock.calls[0][0];
    expect(copied).toContain("http://localhost:28090/mcp/v/review");
    expect(copied).not.toContain(":8090");
  });

  it("copies a setup snippet that carries the reachable address", async () => {
    const writeText = vi.fn().mockResolvedValue();
    vi.stubGlobal("navigator", {
      ...window.navigator,
      clipboard: { writeText },
    });
    state.gateway = { baseUrl: "http://localhost:8090/v1" };
    show();
    fireEvent.click(screen.getByRole("button", { name: "Copy Client setup" }));
    expect(writeText).toHaveBeenCalledTimes(1);
    expect(writeText.mock.calls[0][0]).toContain(
      "http://localhost:28090/mcp/v/review",
    );
    expect(writeText.mock.calls[0][0]).not.toContain(":8090");
  });
});

import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import ConnectTab from "./ConnectTab";
import { clientInstalls } from "./clientInstalls";

const featureState = vi.hoisted(() => ({
  clientOAuth: false,
  clientOAuthOff: true,
  baseUrl: "https://org-gateway.example.test/v1",
}));

vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    data: {
      mcp: { enabled: true, virtual_servers: { review: { title: "Review" } } },
    },
  }),
}));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gateway: { baseUrl: featureState.baseUrl },
    hosted: false,
  }),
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
    clientOAuth: featureState.clientOAuth,
    catalogConnect: true,
    off: {
      catalog: false,
      credentialVault: false,
      virtualServers: false,
      clientOAuth: featureState.clientOAuthOff,
    },
  }),
  useMCPReleaseGuard: () => () => {},
}));

const renderTab = () =>
  render(
    <MemoryRouter>
      <ThemeProvider theme={createTheme()}>
        <ConnectTab gatewayId="org-gateway" />
      </ThemeProvider>
    </MemoryRouter>,
  );

describe("ConnectTab client OAuth capability gating (OME-1898)", () => {
  it("disables browser-OAuth clients and clears OAuth snippets when client_oauth is false", () => {
    featureState.clientOAuth = false;
    featureState.clientOAuthOff = true;

    const rows = Object.fromEntries(
      clientInstalls("https://org-gateway.example.test/v1", "review", {
        clientOAuth: false,
      }).map((row) => [row.id, row]),
    );
    expect(rows.claude.oauthUnavailable).toBe(true);
    expect(rows.claude.snippet).toBe("");
    expect(rows.chatgpt.oauthUnavailable).toBe(true);
    expect(rows.chatgpt.snippet).toBe("");
    expect(rows["claude-code"].oauthUnavailable).toBeFalsy();
    expect(rows["claude-code"].snippet).toContain("Authorization: Bearer $FUTUREAGI_KEY");

    renderTab();
    expect(
      screen.getByText(/Browser OAuth sign-in is disabled on this gateway/i),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Use a scoped gateway API key \(Recommended\)/i),
    ).toBeInTheDocument();

    fireEvent.mouseDown(screen.getByLabelText("Client"));
    const claudeItem = screen.getByRole("option", {
      name: /Claude web and Desktop \(Requires client OAuth\)/i,
    });
    const chatgptItem = screen.getByRole("option", {
      name: /ChatGPT \(Requires client OAuth\)/i,
    });
    expect(claudeItem).toHaveAttribute("aria-disabled", "true");
    expect(chatgptItem).toHaveAttribute("aria-disabled", "true");
  });

  it("enables browser-OAuth clients and keeps OAuth snippets when client_oauth is true", () => {
    featureState.clientOAuth = true;
    featureState.clientOAuthOff = false;

    const rows = Object.fromEntries(
      clientInstalls("https://org-gateway.example.test/v1", "review", {
        clientOAuth: true,
      }).map((row) => [row.id, row]),
    );
    expect(rows.claude.oauthUnavailable).toBe(false);
    expect(rows.claude.snippet).toBe(
      "https://org-gateway.example.test/mcp/v/review",
    );
    expect(rows.chatgpt.oauthUnavailable).toBe(false);
    expect(rows.chatgpt.snippet).toBe(
      "https://org-gateway.example.test/mcp/v/review",
    );

    renderTab();
    expect(
      screen.queryByText(/Browser OAuth sign-in is disabled on this gateway/i),
    ).not.toBeInTheDocument();

    fireEvent.mouseDown(screen.getByLabelText("Client"));
    const claudeItem = screen.getByRole("option", {
      name: "Claude web and Desktop",
    });
    expect(claudeItem).not.toHaveAttribute("aria-disabled", "true");
    fireEvent.click(claudeItem);
    expect(screen.getByLabelText("Client setup").value).toBe(
      "https://org-gateway.example.test/mcp/v/review",
    );
  });

  it("replaces Copy URL and snippets with setup guidance when gateway URL is a placeholder", () => {
    featureState.clientOAuth = false;
    featureState.clientOAuthOff = true;
    featureState.baseUrl = "https://YOUR_GATEWAY_URL/v1";

    expect(() =>
      clientInstalls("https://YOUR_GATEWAY_URL/v1", "review", {
        clientOAuth: true,
      }),
    ).toThrow(/not configured/i);

    renderTab();
    expect(
      screen.getByText(/The gateway URL is not configured/i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/YOUR_GATEWAY_URL/i)).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Gateway endpoint")).not.toBeInTheDocument();

    featureState.baseUrl = "https://org-gateway.example.test/v1";
  });
});

import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, fireEvent } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({ get: vi.fn(), delete: vi.fn() }));

// Only the HTTP client is replaced: the list is merged by the real
// fetchConnectors from the server's three answers.
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: mocks.get, delete: mocks.delete, post: vi.fn() },
}));

import { endpoints } from "src/utils/axios";
import CustomizePanel from "../CustomizePanel";

const OWN = {
  id: "0b9c1c70-0000-4000-8000-000000000001",
  name: "DeepWiki",
  server_url: "https://mcp.deepwiki.com/mcp",
  auth_type: "none",
  is_active: true,
  is_verified: true,
};

const ANSWERS = () => ({
  [endpoints.falconAI.connectors]: { results: [OWN] },
  [endpoints.falconAI.connector(OWN.id)]: { result: OWN },
  [endpoints.gateway.connectorCatalog]: {
    results: [
      {
        id: "tavily",
        name: "Tavily",
        connected: true,
        servers: [{ server_id: "tavily", connected: true }],
      },
    ],
  },
  [endpoints.gateway.orgConfig.active]: {
    status: true,
    result: {
      mcp: {
        enabled: true,
        servers: {
          tavily: { url: "https://mcp.tavily.com/mcp/" },
          "internal-wiki": { url: "https://wiki.example/mcp" },
        },
      },
    },
  },
});

const open = async (name) => {
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <CustomizePanel />
    </QueryClientProvider>,
  );
  fireEvent.click(await screen.findByText("Connectors"));
  mocks.get.mockClear();
  fireEvent.click(await screen.findByText(name));
};

describe("Customize panel: servers of the organization's AI Gateway", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.get.mockImplementation((url) => {
      const answers = ANSWERS();
      if (url in answers) return Promise.resolve({ data: answers[url] });
      if (url === endpoints.falconAI.skills)
        return Promise.resolve({ data: { results: [] } });
      return Promise.reject(new Error(`404 ${url}`));
    });
  });

  it.each([
    ["internal-wiki", "/dashboard/gateway/mcp?tab=servers"],
    ["Tavily", "/dashboard/gateway/connectors?app=tavily"],
  ])("opens %s and leads to where it is managed", async (name, href) => {
    await open(name);

    expect(
      await screen.findByTestId("gateway-server-detail"),
    ).toHaveTextContent(
      "This server belongs to your organization's AI Gateway.",
    );
    expect(
      screen.getByRole("link", { name: "Open in AI Gateway" }),
    ).toHaveAttribute("href", href);
    // None of the actions that only Chat's own connectors have.
    for (const action of ["Edit", "Re-authenticate", "Disconnect"])
      expect(
        screen.queryByRole("button", { name: action }),
      ).not.toBeInTheDocument();
    // Its name is no id the connector API knows.
    expect(mocks.get).not.toHaveBeenCalled();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows the address of a server added by hand", async () => {
    await open("internal-wiki");
    expect(
      await screen.findByText("https://wiki.example/mcp"),
    ).toBeInTheDocument();
  });

  it("keeps the actions of Chat's own connectors", async () => {
    await open("DeepWiki");
    expect(
      await screen.findByRole("button", { name: "Disconnect" }),
    ).toBeInTheDocument();
    expect(mocks.get).toHaveBeenCalledWith(
      endpoints.falconAI.connector(OWN.id),
    );
  });
});

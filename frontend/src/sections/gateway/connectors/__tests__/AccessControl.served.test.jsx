import React from "react";
import { expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderMcp } from "../../mcp/testing/renderMcp";
import AccessControl from "../components/AccessControl";

vi.mock("../../shell/page-status", async (importOriginal) => ({
  ...(await importOriginal()),
  isGatewayControlHidden: () => false,
}));
vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(async (url) => ({
      data: {
        result:
          url === "/keys/"
            ? []
            : [
                {
                  name: "fixture__current",
                  upstream_name: "current",
                  server_id: "fixture",
                  identity: {
                    platform: "other",
                    toolkit_slug: "",
                    toolkit_name: "",
                  },
                },
              ],
      },
    })),
  },
  endpoints: {
    gateway: {
      mcpServedTools: () => "/served/",
      apiKeys: "/keys/",
      config: () => "/config/",
    },
  },
}));
vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../../mcp/testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

// A connected app's drawer reads short: the tools on the connection with
// their access. The live served-tools panel (key and group pickers, the
// virtual server's view) stays closed behind one Advanced details control,
// and reads live tools independently of the tools stored at the add.
it("keeps live served tools behind one Advanced details control", async () => {
  renderMcp(
    <AccessControl
      gatewayId="default"
      canManage
      appName="Fixture"
      provider={{}}
      server={{
        server_id: "fixture",
        virtual_server: { slug: "eng" },
        tools: [
          { name: "historical", access: "allowed" },
          { name: "remove_page", access: "approval_required" },
        ],
      }}
    />,
  );
  expect(screen.getByText("Tools recorded at setup")).toBeInTheDocument();
  expect(screen.getByText("historical")).toBeInTheDocument();
  expect(screen.getByText("Allowed")).toBeInTheDocument();
  expect(screen.getByText("Needs approval")).toBeInTheDocument();
  expect(screen.queryByText(/^Served tools/)).toBeNull();
  expect(screen.queryByText("As seen by key")).toBeNull();
  expect(screen.queryByText("Virtual server")).toBeNull();

  const advanced = screen.getAllByRole("button", { name: "Advanced details" });
  expect(advanced).toHaveLength(1);
  expect(advanced[0]).toHaveAttribute("aria-expanded", "false");
  await userEvent.click(advanced[0]);

  expect(await screen.findByText("fixture__current")).toBeInTheDocument();
  expect(screen.getByText("Served tools (1)")).toBeInTheDocument();
  expect(screen.getByText("Virtual server")).toBeInTheDocument();
  expect(screen.getByText("eng")).toBeInTheDocument();
  // The stored tools stay where they were, beside the live ones.
  expect(screen.getByText("historical")).toBeInTheDocument();
});

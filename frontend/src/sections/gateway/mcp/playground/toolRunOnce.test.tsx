import type { ReactNode } from "react";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import type { AxiosResponse, InternalAxiosRequestConfig } from "axios";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";

import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import axiosInstance from "src/utils/axios";
import TryTool from "../../connectors/components/TryTool";
import { renderMcp } from "../testing/renderMcp";
import PlaygroundTab from "./PlaygroundTab";

const TOOL = { name: "notes__list", server_id: "notes" };
vi.mock("../hooks/useMCPConfig", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../hooks/useMCPConfig")>()),
  useMCPStatus: () => ({ data: { enabled: true } }),
  useMCPTools: () => ({ data: [TOOL], refetch: vi.fn() }),
}));
vi.mock("../hooks/useMCPReleaseFeatures", () => ({
  useMCPReleaseFeatures: () => ({ virtualServers: true }),
}));
vi.mock("../../connectors/hooks/useConnectorCatalog", () => ({
  useConnectorCatalog: () => ({ data: { apps: [] } }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "viewer-a" } }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8, currentOrganizationId: "org-a" }),
}));

// The runs that the API client sent, each open until the test answers it.
const sent: Array<() => void> = [];
const realAdapter = axiosInstance.defaults.adapter;

// The client checks requests against it, and the first load takes seconds.
beforeAll(async () => {
  await loadOpenApiContract();
}, 60_000);
beforeEach(() => {
  sent.length = 0;
  axiosInstance.defaults.adapter = (config: InternalAxiosRequestConfig) =>
    new Promise<AxiosResponse>((resolve) => {
      sent.push(() =>
        resolve({
          status: 200,
          statusText: "",
          headers: {},
          config,
          data: { status: true, result: { content: [], is_error: false } },
        }),
      );
    });
});
afterEach(() => {
  axiosInstance.defaults.adapter = realAdapter;
});

const playground = <PlaygroundTab gatewayId="gw-1" />;
const drawer = (
  <TryTool
    gatewayId="gw-1"
    app={{ id: "notes", name: "Notes" }}
    server={{ server_id: "notes" }}
    canManage
  />
);
const openDrawer = () =>
  fireEvent.click(screen.getByRole("button", { name: "Try a tool" }));
const runButton = () => screen.getByRole("button", { name: /^Run/ });

describe("a runner that is closed while its run is open", () => {
  it.each<[string, ReactNode, () => void]>([
    ["the playground", playground, () => {}],
    ["an app's drawer", drawer, openDrawer],
  ])("sends no second run from %s", async (_, runner, open) => {
    const view = renderMcp(runner, { route: "/?tool=notes__list" });
    open();
    fireEvent.click(runButton());
    await waitFor(() => expect(sent).toHaveLength(1));

    view.rerender(<p>Another page</p>);
    expect(screen.queryByRole("button", { name: /^Run/ })).toBeNull();
    view.rerender(runner);
    open();

    expect(runButton()).toBeDisabled();
    fireEvent.click(runButton());
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(sent).toHaveLength(1);

    act(() => sent[0]());
    await waitFor(() => expect(runButton()).toBeEnabled());
    fireEvent.click(runButton());
    await waitFor(() => expect(sent).toHaveLength(2));
  });
});

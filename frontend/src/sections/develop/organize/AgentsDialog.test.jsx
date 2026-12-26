import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import {
  QueryClient,
  QueryClientProvider,
  useQuery,
} from "@tanstack/react-query";

const fixtures = vi.hoisted(() => ({
  get: vi.fn(),
  put: vi.fn(),
  workspace: "workspace-a",
}));
vi.mock("src/utils/axios", () => ({
  default: { get: fixtures.get, put: fixtures.put },
  endpoints: {
    develop: { updateDataset: (id) => `/edit/${id}/` },
    agentPlayground: { listGraphs: "/graphs/" },
  },
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-a" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: fixtures.workspace }),
}));
import AgentsDialog from "./AgentsDialog";
import { setRealBackendForTests } from "src/sections/develop/realBackendCaps";

const graph = {
  id: "11111111-1111-4111-8111-111111111111",
  name: "Support agent",
  active_version_number: 3,
};
const dataset = { id: "dataset-a", name: "Support cases", agent_ids: [] };
let client;
function DatasetList({ load }) {
  useQuery({ queryKey: ["datasets", "list"], queryFn: load });
  return null;
}
DatasetList.propTypes = { load: PropTypes.func.isRequired };
function mount(datasets = [dataset], { listLoad } = {}) {
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const close = vi.fn();
  const done = vi.fn();
  const tree = () => (
    <QueryClientProvider client={client}>
      {listLoad && <DatasetList load={listLoad} />}
      <AgentsDialog open datasets={datasets} onClose={close} onDone={done} />
    </QueryClientProvider>
  );
  const view = render(tree());
  return { close, done, ...view, refresh: () => view.rerender(tree()) };
}
const graphs = (items = [graph]) => ({
  data: { result: { graphs: items, metadata: { total_pages: 1 } } },
});

beforeEach(() => {
  vi.clearAllMocks();
  fixtures.workspace = "workspace-a";
  fixtures.get.mockResolvedValue(graphs());
  fixtures.put.mockResolvedValue({ data: { status: true } });
});
afterEach(() => {
  cleanup();
  client?.clear();
});

describe("agent attachments", () => {
  it("sends only the selected ids and reads saved selections on reopening", async () => {
    const view = mount();
    fireEvent.click(
      await screen.findByRole("checkbox", { name: "Support agent · v3" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(view.close).toHaveBeenCalledOnce());
    expect(fixtures.put).toHaveBeenCalledWith("/edit/dataset-a/", {
      attach_agent_ids: [graph.id],
    });
    expect(view.done).toHaveBeenCalledWith({
      variant: "success",
      message: "Updated agents on 1 dataset",
    });
    view.unmount();
    mount([{ ...dataset, agent_ids: [graph.id] }]);
    expect(
      await screen.findByRole("checkbox", { name: "Support agent · v3" }),
    ).toBeChecked();
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(fixtures.put).toHaveBeenLastCalledWith("/edit/dataset-a/", {
        detach_agent_ids: [graph.id],
      }),
    );
  });

  it("freezes choices and dismiss controls during a save", async () => {
    let finish;
    fixtures.put.mockImplementation(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    const view = mount();
    fireEvent.click(await screen.findByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(fixtures.put).toHaveBeenCalledOnce());
    expect(screen.getByRole("checkbox")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(view.close).not.toHaveBeenCalled();
    finish({ data: { status: true } });
    await waitFor(() => expect(view.close).toHaveBeenCalledOnce());
  });

  it("closes only after the dataset list has reloaded the saved ids", async () => {
    let reload;
    const listLoad = vi
      .fn()
      .mockResolvedValueOnce([dataset])
      .mockImplementation(
        () =>
          new Promise((resolve) => {
            reload = resolve;
          }),
      );
    const view = mount([dataset], { listLoad });
    await waitFor(() => expect(listLoad).toHaveBeenCalledOnce());
    fireEvent.click(await screen.findByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(listLoad).toHaveBeenCalledTimes(2));
    expect(fixtures.put).toHaveBeenCalledOnce();
    expect(view.close).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    reload([{ ...dataset, agent_ids: [graph.id] }]);
    await waitFor(() => expect(view.close).toHaveBeenCalledOnce());
  });

  it("saves around an attached id that no longer names an agent", async () => {
    const gone = "99999999-9999-4999-8999-999999999999";
    const view = mount([{ ...dataset, agent_ids: [gone] }]);
    fireEvent.click(
      await screen.findByRole("checkbox", { name: "Support agent · v3" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(view.close).toHaveBeenCalledOnce());
    expect(screen.queryByRole("alert")).toBeNull();
    expect(fixtures.put.mock.calls).toEqual([
      ["/edit/dataset-a/", { attach_agent_ids: [graph.id] }],
    ]);
  });

  it("promises only what the real dataset list shows", async () => {
    setRealBackendForTests(true);
    try {
      mount();
      expect(
        await screen.findByText("Attach this dataset to the agents it tests."),
      ).toBeTruthy();
      expect(screen.queryByText(/Agent filter/)).toBeNull();
    } finally {
      setRealBackendForTests(null);
    }
  });

  it("retains the dialog and server sentence when all writes fail", async () => {
    fixtures.put.mockRejectedValue({
      response: { data: { result: "Agent not found" } },
    });
    const view = mount();
    fireEvent.click(await screen.findByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Agent not found",
    );
    expect(view.close).not.toHaveBeenCalled();
    expect(screen.getByRole("checkbox")).toBeChecked();
  });

  it("refuses saves while cached options are being refreshed or failed", async () => {
    let reject;
    const view = mount();
    fireEvent.click(await screen.findByRole("checkbox"));
    fixtures.get.mockImplementation(
      () =>
        new Promise((_, fail) => {
          reject = fail;
        }),
    );
    client.invalidateQueries({ queryKey: ["datasets", "org", "agent-graphs"] });
    await waitFor(() => expect(fixtures.get).toHaveBeenCalledTimes(2));
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    reject(new Error("Unavailable"));
    await screen.findByText("Could not load agents. Close and try again.");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(fixtures.put).not.toHaveBeenCalled();
    expect(view.close).not.toHaveBeenCalled();
  });

  it("keeps workspace options in separate query entries", async () => {
    const view = mount();
    await screen.findByRole("checkbox", { name: "Support agent · v3" });
    fixtures.workspace = "workspace-b";
    fixtures.get.mockResolvedValue(graphs([]));
    view.refresh();
    await screen.findByText("This workspace has no agents.");
    expect(
      screen.queryByRole("checkbox", { name: "Support agent · v3" }),
    ).toBeNull();
    expect(fixtures.get).toHaveBeenCalledTimes(2);
  });

  it("fetches every options page before enabling a save", async () => {
    fixtures.get
      .mockResolvedValueOnce({
        data: { result: { graphs: [graph], metadata: { total_pages: 2 } } },
      })
      .mockResolvedValueOnce(
        graphs([
          {
            ...graph,
            id: "22222222-2222-4222-8222-222222222222",
            name: "Review agent",
          },
        ]),
      );
    mount();
    await screen.findByRole("checkbox", { name: "Review agent · v3" });
    expect(screen.getAllByRole("checkbox")).toHaveLength(2);
    expect(fixtures.get).toHaveBeenNthCalledWith(
      2,
      "/graphs/",
      expect.objectContaining({ params: { page_number: 2 } }),
    );
  });
});

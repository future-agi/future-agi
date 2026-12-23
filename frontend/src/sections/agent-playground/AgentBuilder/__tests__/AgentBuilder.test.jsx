/* eslint-disable react/prop-types */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient } from "@tanstack/react-query";
import { Link, Route, Routes } from "react-router-dom";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import AgentBuilder from "../AgentBuilder";
import { useAgentPlaygroundStore } from "../../store";

// Only the panels around the canvas are replaced: the version query, its cache
// and the store are the real ones.
vi.mock("../NodeSelectionPanel", () => ({
  default: ({ disabled }) => (
    <button type="button" disabled={disabled}>
      Add step
    </button>
  ),
}));
vi.mock("../GraphView", () => ({ default: () => <div>Canvas</div> }));
vi.mock("../EmptyView", () => ({ default: () => null }));
vi.mock("../NodeDrawer", () => ({ NodeDrawer: () => null }));
vi.mock("../GlobalVariablesPanel/GlobalVariablePanel", () => ({
  default: () => null,
}));
vi.mock("../BuilderActions", () => ({ default: () => null }));
vi.mock("../RunAgentPanel/RunAgentPanel", () => ({ default: () => null }));

vi.mock("../../hooks/useCanEditAgent", () => ({
  default: () => ({ canEditAgent: true, isReadOnly: false }),
}));

vi.mock("../../hooks/useExecutionSync", () => ({
  default: () => ({
    executionData: null,
    executionStatusRef: { current: null },
    isExecutionRefused: false,
  }),
}));

const OLD_URL = "https://api.example.com/users";
const NEW_URL = "https://api.example.com/v2/users";

// GraphVersionDetailSerializer (futureagi/agent_playground/serializers), wrapped
// by success_response (futureagi/tfc/utils/general_methods.py).
const versionAnswer = (id, url) => ({
  data: {
    status: true,
    result: {
      id,
      version_number: 1,
      status: "draft",
      tags: [],
      commit_message: null,
      created_at: "2026-01-01T00:00:00Z",
      nodes: [
        {
          id: "http-1",
          type: "atomic",
          name: "fetch_users",
          config: {
            method: "GET",
            url,
            headers: {},
            body: null,
            auth: { type: "none" },
            timeout: 30,
            retries: 0,
          },
          position: { x: 0, y: 0 },
          node_template_id: "tpl-http",
          node_template_name: "http_request",
          ref_graph_version_id: null,
          ref_graph_name: null,
          ref_graph_id: null,
          prompt_template: null,
          node_connection: null,
          input_mappings: null,
          ports: [
            {
              id: "port-out",
              key: "response",
              display_name: "response_1",
              direction: "output",
              data_schema: { type: "object" },
              required: true,
              default_value: null,
              metadata: {},
              ref_port_id: null,
            },
          ],
        },
      ],
      node_connections: [],
    },
  },
});

const canvasUrl = () =>
  useAgentPlaygroundStore.getState().nodes[0]?.data.config.url;

describe("AgentBuilder — reading the version", () => {
  let client;
  let request;
  let serverUrl;

  const openBuilder = () =>
    render(
      <>
        <Link to="/agents/agent-1/build?version=version-2">New draft</Link>
        <Routes>
          <Route path="/agents/:agentId/build" element={<AgentBuilder />} />
        </Routes>
      </>,
      { queryClient: client },
    );

  beforeEach(() => {
    useAgentPlaygroundStore.getState().reset();
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    serverUrl = OLD_URL;
    request = vi.spyOn(axios, "get").mockImplementation((url) => {
      if (
        url !== endpoints.agentPlayground.versionDetail("agent-1", "version-1")
      ) {
        throw new Error(`Unexpected request: ${url}`);
      }
      return Promise.resolve(versionAnswer("version-1", serverUrl));
    });
    window.history.replaceState(
      {},
      "",
      "/agents/agent-1/build?version=version-1",
    );
  });

  afterEach(() => {
    client.clear();
    request.mockRestore();
  });

  it("shows a step's saved settings after leaving the tab and coming back", async () => {
    const firstVisit = openBuilder();
    await waitFor(() => expect(canvasUrl()).toBe(OLD_URL));

    // The step is saved with its own request, so the cached version stays old.
    serverUrl = NEW_URL;
    firstVisit.unmount();

    openBuilder();
    await waitFor(() => expect(canvasUrl()).toBe(NEW_URL));
    expect(request).toHaveBeenCalledTimes(2);
  });

  it("keeps a step open when the version read again did not change", async () => {
    const firstVisit = openBuilder();
    await waitFor(() => expect(canvasUrl()).toBe(OLD_URL));
    firstVisit.unmount();

    openBuilder();
    const { nodes, setSelectedNode } = useAgentPlaygroundStore.getState();
    act(() => setSelectedNode(nodes[0]));
    await waitFor(() => expect(request).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(client.isFetching()).toBe(0));
    // The query hands its answer to the page in a later task.
    await act(() => new Promise((resolve) => setTimeout(resolve, 0)));

    expect(useAgentPlaygroundStore.getState().selectedNode?.id).toBe("http-1");
  });

  it("does not read a draft that was just created from the canvas", async () => {
    openBuilder();
    await waitFor(() => expect(canvasUrl()).toBe(OLD_URL));

    // A new draft is put in the cache from the answer that created it; reading
    // it again would reload the canvas over edits made in the meantime.
    client.setQueryData(
      ["agent-playground", "version-detail", "agent-1", "version-2"],
      versionAnswer("version-2", NEW_URL),
    );
    fireEvent.click(screen.getByText("New draft"));

    await waitFor(() => expect(canvasUrl()).toBe(NEW_URL));
    expect(request).toHaveBeenCalledTimes(1);
  });

  // Leaves the next read of a version open until the returned function is
  // called with its answer.
  const holdNextRead = () => {
    let answer;
    request.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    return (response) => act(async () => answer(response));
  };

  it("opens no step and adds none until the version is read again", async () => {
    const firstVisit = openBuilder();
    expect(await screen.findByText("Canvas")).toBeInTheDocument();
    firstVisit.unmount();

    const answerRead = holdNextRead();
    openBuilder();
    await waitFor(() => expect(request).toHaveBeenCalledTimes(2));
    await act(() => new Promise((resolve) => setTimeout(resolve, 0)));
    expect(screen.queryByText("Canvas")).toBeNull();
    expect(screen.getByText("Add step")).toBeDisabled();

    await answerRead(versionAnswer("version-1", NEW_URL));
    expect(await screen.findByText("Canvas")).toBeInTheDocument();
    expect(screen.getByText("Add step")).toBeEnabled();
    expect(canvasUrl()).toBe(NEW_URL);
  });

  it("opens the version it already has when reading it again fails", async () => {
    const firstVisit = openBuilder();
    expect(await screen.findByText("Canvas")).toBeInTheDocument();
    firstVisit.unmount();

    request.mockImplementationOnce(() =>
      Promise.reject(new Error("Network Error")),
    );
    openBuilder();

    expect(await screen.findByText("Canvas")).toBeInTheDocument();
    expect(screen.getByText("Add step")).toBeEnabled();
    expect(request).toHaveBeenCalledTimes(2);
    expect(canvasUrl()).toBe(OLD_URL);
  });

  it("keeps the canvas open for a new draft and while it is read later", async () => {
    openBuilder();
    expect(await screen.findByText("Canvas")).toBeInTheDocument();

    const draftKey = [
      "agent-playground",
      "version-detail",
      "agent-1",
      "version-2",
    ];
    client.setQueryData(draftKey, versionAnswer("version-2", NEW_URL));
    fireEvent.click(screen.getByText("New draft"));
    expect(screen.getByText("Canvas")).toBeInTheDocument();
    expect(screen.getByText("Add step")).toBeEnabled();
    expect(request).toHaveBeenCalledTimes(1);

    // Saving an agent asks for its version again while the canvas is open.
    const answerRead = holdNextRead();
    act(() => {
      client.invalidateQueries({ queryKey: draftKey });
    });
    await waitFor(() => expect(request).toHaveBeenCalledTimes(2));
    await act(() => new Promise((resolve) => setTimeout(resolve, 0)));
    expect(screen.getByText("Canvas")).toBeInTheDocument();
    expect(screen.getByText("Add step")).toBeEnabled();
    await answerRead(versionAnswer("version-2", NEW_URL));
  });
});

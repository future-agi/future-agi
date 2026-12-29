import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient } from "@tanstack/react-query";
import { Route, Routes } from "react-router-dom";
import {
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
} from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import {
  resetAgentPlaygroundStore,
  useAgentPlaygroundStore,
} from "../../store";
import AgentBuilder from "../AgentBuilder";

vi.mock("@xyflow/react", () => {
  function MockReactFlowProvider({ children }) {
    return <div>{children}</div>;
  }
  MockReactFlowProvider.propTypes = { children: PropTypes.node };
  return { ReactFlowProvider: MockReactFlowProvider };
});

vi.mock("../NodeSelectionPanel", () => ({
  default: (props) => (
    <div
      data-testid="node-selection-panel"
      data-disabled={String(props.disabled)}
    />
  ),
}));

vi.mock("../GraphView", () => ({
  default: () => <div data-testid="graph-view" />,
}));

vi.mock("../EmptyView", () => ({
  default: () => <div data-testid="empty-view" />,
}));

vi.mock("../TemplateLoadingOverlay", () => ({
  default: () => <div data-testid="template-loading" />,
}));

vi.mock("../NodeDrawer", () => ({
  NodeDrawer: () => null,
}));

vi.mock("../GlobalVariablesPanel/GlobalVariablePanel", () => ({
  default: () => null,
}));

vi.mock("../SaveDraftProvider", () => ({
  default: (props) => <div>{props.children}</div>,
}));

vi.mock("../BuilderActions", () => ({
  default: () => <div data-testid="builder-actions" />,
}));

vi.mock("../RunAgentPanel/RunAgentPanel", () => ({
  default: () => null,
}));

vi.mock("../../hooks/useExecutionSync", () => ({
  default: () => ({
    executionData: null,
    executionStatusRef: { current: null },
    isExecutionRefused: false,
  }),
}));

vi.mock("../../hooks/useCanEditAgent", () => ({
  default: () => ({ isReadOnly: false }),
}));

const GRAPH_ID = "graph-1";
const VERSION_ID = "v-1";

const versionResponse = (id = VERSION_ID, versionNumber = 1) => ({
  data: {
    result: {
      id,
      version_number: versionNumber,
      status: "active",
      nodes: [],
      edges: [],
    },
  },
});

const versionsResponse = (versions) => ({
  data: { result: { versions, metadata: { next_page: null } } },
});

const SERVER_ERROR = {
  status: false,
  result: "Internal server error",
  statusCode: 500,
};

function renderBuilder(route) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = renderWithRouter(
    <Routes>
      <Route
        path="/dashboard/agents/playground/:agentId/build"
        element={<AgentBuilder />}
      />
      <Route
        path="/dashboard/agents/playground"
        element={<div data-testid="agents-list-page" />}
      />
    </Routes>,
    { route, queryClient },
  );
  return { view, queryClient };
}

describe("AgentBuilder", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    resetAgentPlaygroundStore();
  });

  it("renders an error state with retry instead of an infinite skeleton when version detail fails", async () => {
    useAgentPlaygroundStore.getState().setCurrentAgent({
      id: GRAPH_ID,
      name: "Support Agent",
      version_id: VERSION_ID,
      version_name: "Version 1",
    });

    let versionCalls = 0;
    vi.spyOn(axios, "get").mockImplementation((url) => {
      if (url === endpoints.agentPlayground.graphVersions(GRAPH_ID)) {
        return Promise.resolve(versionsResponse([]));
      }
      versionCalls += 1;
      if (versionCalls === 1) return Promise.reject(SERVER_ERROR);
      return Promise.resolve(versionResponse());
    });

    const { view, queryClient } = renderBuilder(
      `/dashboard/agents/playground/${GRAPH_ID}/build?version=${VERSION_ID}`,
    );

    try {
      expect(
        await screen.findByText("Couldn't load this version"),
      ).toBeInTheDocument();
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Try again in a moment.",
      );
      expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
      expect(screen.getByTestId("node-selection-panel")).toHaveAttribute(
        "data-disabled",
        "true",
      );
      expect(screen.queryByTestId("builder-actions")).not.toBeInTheDocument();

      fireEvent.click(screen.getByRole("button", { name: "Retry" }));

      expect(await screen.findByTestId("graph-view")).toBeInTheDocument();
      expect(versionCalls).toBe(2);
    } finally {
      view.unmount();
      queryClient.clear();
    }
  });

  it("ignores ?version=undefined and loads the current agent version instead", async () => {
    useAgentPlaygroundStore.getState().setCurrentAgent({
      id: GRAPH_ID,
      name: "Support Agent",
      version_id: VERSION_ID,
      version_name: "Version 1",
    });

    const getSpy = vi.spyOn(axios, "get").mockImplementation((url) => {
      if (
        url === endpoints.agentPlayground.versionDetail(GRAPH_ID, VERSION_ID)
      ) {
        return Promise.resolve(versionResponse());
      }
      throw new Error(`Unexpected request: ${url}`);
    });

    const { view, queryClient } = renderBuilder(
      `/dashboard/agents/playground/${GRAPH_ID}/build?version=undefined`,
    );

    try {
      expect(await screen.findByTestId("graph-view")).toBeInTheDocument();
      expect(getSpy).toHaveBeenCalledWith(
        endpoints.agentPlayground.versionDetail(GRAPH_ID, VERSION_ID),
      );
      expect(getSpy).not.toHaveBeenCalledWith(
        endpoints.agentPlayground.versionDetail(GRAPH_ID, "undefined"),
      );
    } finally {
      view.unmount();
      queryClient.clear();
    }
  });

  it("renders an error state instead of an infinite skeleton when the agent has no version to load", async () => {
    useAgentPlaygroundStore.getState().setCurrentAgent({
      id: GRAPH_ID,
      name: "Support Agent",
      version_id: undefined,
      version_name: "",
    });

    const getSpy = vi.spyOn(axios, "get");

    const { view, queryClient } = renderBuilder(
      `/dashboard/agents/playground/${GRAPH_ID}/build`,
    );

    try {
      expect(
        await screen.findByText("No version available"),
      ).toBeInTheDocument();
      expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
      expect(getSpy).not.toHaveBeenCalled();

      fireEvent.click(screen.getByRole("button", { name: "Back to agents" }));
      expect(await screen.findByTestId("agents-list-page")).toBeInTheDocument();
    } finally {
      view.unmount();
      queryClient.clear();
    }
  });

  it("offers active-version recovery when a stale URL version fails while currentAgent has an active version", async () => {
    useAgentPlaygroundStore.getState().setCurrentAgent({
      id: GRAPH_ID,
      name: "Support Agent",
      version_id: VERSION_ID,
      version_name: "Version 1",
    });

    const badVersionId = "deleted-version";
    vi.spyOn(axios, "get").mockImplementation((url) => {
      if (url === endpoints.agentPlayground.graphVersions(GRAPH_ID)) {
        return Promise.resolve(
          versionsResponse([
            { id: "v-draft", version_number: 2, status: "draft" },
            { id: VERSION_ID, version_number: 1, status: "active" },
          ]),
        );
      }
      if (
        url === endpoints.agentPlayground.versionDetail(GRAPH_ID, badVersionId)
      ) {
        return Promise.reject({
          status: false,
          result: "Version not found",
          statusCode: 404,
        });
      }
      if (
        url === endpoints.agentPlayground.versionDetail(GRAPH_ID, VERSION_ID)
      ) {
        return Promise.resolve(versionResponse());
      }
      throw new Error(`Unexpected request: ${url}`);
    });

    const { view, queryClient } = renderBuilder(
      `/dashboard/agents/playground/${GRAPH_ID}/build?version=${badVersionId}`,
    );

    try {
      expect(
        await screen.findByText("Couldn't load this version"),
      ).toBeInTheDocument();
      fireEvent.click(
        await screen.findByRole("button", { name: "Open active version" }),
      );

      await waitFor(() => {
        expect(screen.getByTestId("graph-view")).toBeInTheDocument();
      });
      expect(window.location.search).toBe(`?version=${VERSION_ID}`);
    } finally {
      view.unmount();
      queryClient.clear();
    }
  });
});

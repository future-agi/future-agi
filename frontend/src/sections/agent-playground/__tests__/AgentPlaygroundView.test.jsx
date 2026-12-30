import React from "react";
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
import { resetAgentPlaygroundStore, useAgentPlaygroundStore } from "../store";
import AgentPlaygroundView from "../AgentPlaygroundView";

vi.mock("../components/Header", () => ({
  default: () => <div data-testid="playground-header" />,
}));

vi.mock("../components/AgentPlayGroundTabs", () => ({
  default: () => <div data-testid="playground-tabs" />,
}));

vi.mock("../components/DraftConfirmationDialog", () => ({
  default: () => null,
}));

vi.mock("../components/SaveAgentDialog", () => ({
  default: () => null,
}));

vi.mock("../components/ExecutionStopDialog", () => ({
  default: () => null,
}));

vi.mock("../hooks/usePrefillRowVariables", () => ({
  default: vi.fn(),
}));

const GRAPH_ID = "graph-1";
const ACTIVE_VERSION_ID = "v-active";

const graphResponse = (
  activeVersion = {
    id: ACTIVE_VERSION_ID,
    version_number: 2,
    status: "active",
  },
) => ({
  data: {
    result: {
      id: GRAPH_ID,
      name: "Support Agent",
      description: "Handles tickets",
      active_version: activeVersion,
    },
  },
});

const versionResponse = (id = ACTIVE_VERSION_ID, versionNumber = 2) => ({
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

const ACTIVE_ROW = {
  id: ACTIVE_VERSION_ID,
  version_number: 2,
  status: "active",
};

const DRAFT_ROW = { id: "v-draft", version_number: 3, status: "draft" };

const SERVER_ERROR = {
  status: false,
  result: "Internal server error",
  statusCode: 500,
};

function renderPlayground(route) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = renderWithRouter(
    <Routes>
      <Route
        path="/dashboard/agents/playground/:agentId"
        element={<AgentPlaygroundView />}
      >
        <Route path="build" element={<div data-testid="builder-outlet" />} />
      </Route>
      <Route
        path="/dashboard/agents/playground"
        element={<div data-testid="agents-list-page" />}
      />
    </Routes>,
    { route, queryClient },
  );
  return { view, queryClient };
}

describe("AgentPlaygroundView", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    resetAgentPlaygroundStore();
  });

  it("ignores literal ?version=undefined, skips /versions/undefined/, and syncs the active version", async () => {
    const getSpy = vi.spyOn(axios, "get").mockImplementation((url) => {
      if (url === endpoints.agentPlayground.graphDetail(GRAPH_ID)) {
        return Promise.resolve(graphResponse());
      }
      throw new Error(`Unexpected request: ${url}`);
    });

    const { view, queryClient } = renderPlayground(
      `/dashboard/agents/playground/${GRAPH_ID}/build?version=undefined`,
    );

    try {
      await waitFor(() => {
        expect(
          useAgentPlaygroundStore.getState().currentAgent?.version_id,
        ).toBe(ACTIVE_VERSION_ID);
      });
      expect(window.location.search).toBe(`?version=${ACTIVE_VERSION_ID}`);
      expect(getSpy).not.toHaveBeenCalledWith(
        endpoints.agentPlayground.versionDetail(GRAPH_ID, "undefined"),
      );
      expect(screen.getByTestId("builder-outlet")).toBeInTheDocument();
    } finally {
      view.unmount();
      queryClient.clear();
    }
  });

  it("does not write ?version=undefined when active_version is absent and clears invalid URL version params", async () => {
    vi.spyOn(axios, "get").mockImplementation((url) => {
      if (url === endpoints.agentPlayground.graphDetail(GRAPH_ID)) {
        return Promise.resolve(graphResponse(null));
      }
      throw new Error(`Unexpected request: ${url}`);
    });

    const { view, queryClient } = renderPlayground(
      `/dashboard/agents/playground/${GRAPH_ID}/build?version=undefined`,
    );

    try {
      await waitFor(() => {
        expect(useAgentPlaygroundStore.getState().currentAgent?.id).toBe(
          GRAPH_ID,
        );
      });
      expect(window.location.search).toBe("");
    } finally {
      view.unmount();
      queryClient.clear();
    }
  });

  it("renders an error state with retry when graph detail fails and recovers on retry", async () => {
    const getSpy = vi
      .spyOn(axios, "get")
      .mockRejectedValueOnce(SERVER_ERROR)
      .mockResolvedValueOnce(graphResponse());

    const { view, queryClient } = renderPlayground(
      `/dashboard/agents/playground/${GRAPH_ID}/build`,
    );

    try {
      expect(
        await screen.findByText("Couldn't load this agent"),
      ).toBeInTheDocument();
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Try again in a moment.",
      );
      expect(screen.queryByTestId("builder-outlet")).not.toBeInTheDocument();

      fireEvent.click(screen.getByRole("button", { name: "Retry" }));

      expect(await screen.findByTestId("builder-outlet")).toBeInTheDocument();
      expect(getSpy).toHaveBeenCalledTimes(2);
    } finally {
      view.unmount();
      queryClient.clear();
    }
  });

  it("renders a version error with active-version recovery when an invalid URL version fails", async () => {
    const badVersionId = "missing-version";
    vi.spyOn(axios, "get").mockImplementation((url) => {
      if (url === endpoints.agentPlayground.graphDetail(GRAPH_ID)) {
        return Promise.resolve(graphResponse(DRAFT_ROW));
      }
      if (url === endpoints.agentPlayground.graphVersions(GRAPH_ID)) {
        return Promise.resolve(versionsResponse([DRAFT_ROW, ACTIVE_ROW]));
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
        url ===
        endpoints.agentPlayground.versionDetail(GRAPH_ID, ACTIVE_VERSION_ID)
      ) {
        return Promise.resolve(versionResponse(ACTIVE_VERSION_ID, 2));
      }
      throw new Error(`Unexpected request: ${url}`);
    });

    const { view, queryClient } = renderPlayground(
      `/dashboard/agents/playground/${GRAPH_ID}/build?version=${badVersionId}`,
    );

    try {
      expect(
        await screen.findByText("Couldn't load this version"),
      ).toBeInTheDocument();
      expect(screen.getByRole("alert")).toHaveTextContent("Version not found");

      const recoverButton = await screen.findByRole("button", {
        name: "Open active version",
      });
      fireEvent.click(recoverButton);

      expect(await screen.findByTestId("builder-outlet")).toBeInTheDocument();
      expect(window.location.search).toBe(`?version=${ACTIVE_VERSION_ID}`);
    } finally {
      view.unmount();
      queryClient.clear();
    }
  });

  it("retries without an active-version shortcut when the active version itself fails", async () => {
    let versionCalls = 0;
    vi.spyOn(axios, "get").mockImplementation((url) => {
      if (url === endpoints.agentPlayground.graphDetail(GRAPH_ID)) {
        return Promise.resolve(graphResponse());
      }
      if (url === endpoints.agentPlayground.graphVersions(GRAPH_ID)) {
        return Promise.resolve(versionsResponse([ACTIVE_ROW]));
      }
      if (
        url ===
        endpoints.agentPlayground.versionDetail(GRAPH_ID, ACTIVE_VERSION_ID)
      ) {
        versionCalls += 1;
        if (versionCalls === 1) return Promise.reject(SERVER_ERROR);
        return Promise.resolve(versionResponse(ACTIVE_VERSION_ID, 2));
      }
      throw new Error(`Unexpected request: ${url}`);
    });

    const { view, queryClient } = renderPlayground(
      `/dashboard/agents/playground/${GRAPH_ID}/build?version=${ACTIVE_VERSION_ID}`,
    );

    try {
      expect(
        await screen.findByText("Couldn't load this version"),
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Open active version" }),
      ).not.toBeInTheDocument();

      fireEvent.click(screen.getByRole("button", { name: "Retry" }));

      expect(await screen.findByTestId("builder-outlet")).toBeInTheDocument();
      expect(versionCalls).toBe(2);
    } finally {
      view.unmount();
      queryClient.clear();
    }
  });

  it("offers the latest version by that name when no version is active", async () => {
    vi.spyOn(axios, "get").mockImplementation((url) => {
      if (url === endpoints.agentPlayground.graphDetail(GRAPH_ID)) {
        return Promise.resolve(graphResponse(DRAFT_ROW));
      }
      if (url === endpoints.agentPlayground.graphVersions(GRAPH_ID)) {
        return Promise.resolve(versionsResponse([DRAFT_ROW]));
      }
      return Promise.reject(SERVER_ERROR);
    });

    const { view, queryClient } = renderPlayground(
      `/dashboard/agents/playground/${GRAPH_ID}/build?version=missing-version`,
    );

    try {
      expect(
        await screen.findByRole("button", { name: "Open latest version" }),
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Open active version" }),
      ).not.toBeInTheDocument();
    } finally {
      view.unmount();
      queryClient.clear();
    }
  });

  it("keeps the agent error screen up with a busy button while the retry runs", async () => {
    vi.spyOn(axios, "get")
      .mockRejectedValueOnce(SERVER_ERROR)
      .mockReturnValue(new Promise(() => {}));

    const { view, queryClient } = renderPlayground(
      `/dashboard/agents/playground/${GRAPH_ID}/build`,
    );

    try {
      fireEvent.click(await screen.findByRole("button", { name: "Retry" }));

      expect(
        await screen.findByRole("button", { name: /Retrying/ }),
      ).toBeDisabled();
      expect(screen.getByText("Couldn't load this agent")).toBeInTheDocument();
      expect(screen.queryByTestId("playground-header")).not.toBeInTheDocument();
    } finally {
      view.unmount();
      queryClient.clear();
    }
  });

  it("keeps the version error and its message up while the retry runs", async () => {
    let versionCalls = 0;
    vi.spyOn(axios, "get").mockImplementation((url) => {
      if (url === endpoints.agentPlayground.graphDetail(GRAPH_ID)) {
        return Promise.resolve(graphResponse());
      }
      if (url === endpoints.agentPlayground.graphVersions(GRAPH_ID)) {
        return Promise.resolve(versionsResponse([ACTIVE_ROW]));
      }
      versionCalls += 1;
      if (versionCalls > 1) return new Promise(() => {});
      return Promise.reject({
        status: false,
        result: "Version not found",
        statusCode: 404,
      });
    });

    const { view, queryClient } = renderPlayground(
      `/dashboard/agents/playground/${GRAPH_ID}/build?version=missing-version`,
    );

    try {
      fireEvent.click(await screen.findByRole("button", { name: "Retry" }));

      expect(
        await screen.findByRole("button", { name: /Retrying/ }),
      ).toBeDisabled();
      expect(screen.getByRole("alert")).toHaveTextContent("Version not found");
      expect(screen.queryByTestId("playground-header")).not.toBeInTheDocument();
    } finally {
      view.unmount();
      queryClient.clear();
    }
  });

  describe("after a rollback", () => {
    // The graph read names the newest version, which the rollback left inactive.
    const NEWEST = { id: "v-2", version_number: 2, status: "inactive" };
    const RESTORED = { id: "v-1", version_number: 1, status: "active" };
    const serve = (pages) =>
      vi.spyOn(axios, "get").mockImplementation((url, config) => {
        if (url === endpoints.agentPlayground.graphDetail(GRAPH_ID))
          return Promise.resolve(graphResponse(NEWEST));
        if (url === endpoints.agentPlayground.graphVersions(GRAPH_ID)) {
          const page = config?.params?.page_number ?? 1;
          return Promise.resolve({
            data: {
              result: {
                versions: pages[page - 1],
                metadata: { next_page: pages[page] ? page + 1 : null },
              },
            },
          });
        }
        return Promise.reject(new Error(`unexpected ${url}`));
      });

    it.each([
      ["the first page of versions", [[NEWEST, RESTORED]]],
      ["a later page of versions", [[NEWEST], [RESTORED]]],
    ])("opens on the active version from %s", async (_, pages) => {
      serve(pages);
      const { view, queryClient } = renderPlayground(
        `/dashboard/agents/playground/${GRAPH_ID}/build`,
      );
      try {
        await waitFor(() =>
          expect(window.location.search).toBe("?version=v-1"),
        );
        expect(useAgentPlaygroundStore.getState().currentAgent).toMatchObject({
          version_id: "v-1",
          version_name: "Version 1",
          version_status: "active",
          is_draft: false,
        });
      } finally {
        view.unmount();
        queryClient.clear();
      }
    });
  });
});

import { beforeEach, describe, expect, it, vi } from "vitest";
import { Route, Routes } from "react-router-dom";
import { renderWithRouter, screen, userEvent } from "src/utils/test-utils";
import axios from "src/utils/axios";
import AgentPlaygroundView from "../AgentPlaygroundView";
import { resetAgentPlaygroundStore, useAgentPlaygroundStore } from "../store";

vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("../components/Header", () => ({
  default: () => <div data-testid="builder-header" />,
}));
vi.mock("../components/AgentPlayGroundTabs", () => ({ default: () => null }));
vi.mock("../components/DraftConfirmationDialog", () => ({
  default: () => null,
}));
vi.mock("../components/SaveAgentDialog", () => ({ default: () => null }));
vi.mock("../components/ExecutionStopDialog", () => ({ default: () => null }));

// What the app's axios rejects with: the server's error envelope and the
// status (futureagi/tests/test_missing_queue_and_agent_answers.py).
const refusal = (statusCode, type, message) => ({
  status: false,
  type,
  code: type,
  detail: message,
  message,
  error: message,
  result: message,
  statusCode,
});
const NO_GRAPH = refusal(404, "not_found", "Graph not found.");
const NO_VERSION = refusal(404, "not_found", "Version not found.");
const SERVER_ERROR = refusal(500, "server_error", "Failed to retrieve graph.");

// GraphDetailSerializer's fields that the view reads.
const GRAPH = {
  id: "graph-1",
  name: "Support agent",
  description: "",
  active_version: { id: "version-1", version_number: 1, status: "active" },
};

const answers = {};
const open = (route) =>
  renderWithRouter(
    <Routes>
      <Route
        path="/dashboard/agents/playground/:agentId"
        element={<AgentPlaygroundView />}
      >
        <Route path="build" element={<div>Builder canvas</div>} />
      </Route>
    </Routes>,
    { route },
  );
const BUILD = "/dashboard/agents/playground/graph-1/build";

beforeEach(() => {
  vi.clearAllMocks();
  resetAgentPlaygroundStore();
  answers.graph = () => ({ data: { status: true, result: GRAPH } });
  answers.version = () => ({
    data: {
      status: true,
      result: { id: "version-1", version_number: 1, status: "active" },
    },
  });
  axios.get.mockImplementation(async (url) =>
    url.includes("/versions/") ? answers.version() : answers.graph(),
  );
});

describe("an agent the playground cannot read", () => {
  it.each([BUILD, `${BUILD}?version=version-1`])(
    "says an unknown or deleted agent was not found (%s)",
    async (route) => {
      answers.graph = () => {
        throw NO_GRAPH;
      };
      answers.version = answers.graph;
      open(route);

      expect(await screen.findByText("Agent not found")).toBeVisible();
      expect(
        screen.getByRole("link", { name: "Back to agents" }),
      ).toHaveAttribute("href", "/dashboard/agents/playground");
      expect(screen.queryByText("Builder canvas")).not.toBeInTheDocument();
      expect(screen.queryByTestId("builder-header")).not.toBeInTheDocument();
    },
  );

  it("leads from a missing version to the agent's current one", async () => {
    const user = userEvent.setup();
    answers.version = () => {
      throw NO_VERSION;
    };
    open(`${BUILD}?version=gone`);
    expect(await screen.findByText("Version not found")).toBeVisible();

    await user.click(
      screen.getByRole("link", { name: "Open the current version" }),
    );

    expect(await screen.findByText("Builder canvas")).toBeVisible();
    expect(screen.queryByText("Version not found")).not.toBeInTheDocument();
    expect(useAgentPlaygroundStore.getState().currentAgent).toMatchObject({
      id: "graph-1",
      version_id: "version-1",
    });
  });

  it("offers to try again after a failed load", async () => {
    const user = userEvent.setup();
    answers.graph = () => {
      throw SERVER_ERROR;
    };
    open(`${BUILD}?version=version-1`);
    expect(await screen.findByText("Couldn't load this agent")).toBeVisible();

    answers.graph = () => ({ data: { status: true, result: GRAPH } });
    await user.click(screen.getByRole("button", { name: "Try again" }));

    expect(await screen.findByText("Builder canvas")).toBeVisible();
    expect(useAgentPlaygroundStore.getState().currentAgent.name).toBe(
      "Support agent",
    );
  });
});

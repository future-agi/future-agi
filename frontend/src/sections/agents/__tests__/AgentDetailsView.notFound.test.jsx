import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Link, Route, Routes } from "react-router";
import { beforeEach, describe, expect, it, vi } from "vitest";
import axios, { endpoints } from "src/utils/axios";
import { render } from "src/utils/test-utils";
import AgentDetailsView from "../AgentDetailsView";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ orgLimit: {} }),
}));
vi.mock("src/api/knowledge-base/files", () => ({
  useKnowledgeBaseList: () => ({ data: [] }),
}));
vi.mock(
  "src/components/custom-model-dropdown/CustomModelDropdownControl",
  () => ({ default: () => null }),
);
vi.mock("../CallLogs/CallLogsView", () => ({ default: () => null }));
vi.mock("../CreateAgentScenarioHelp", () => ({
  default: () => <div>Scenario help</div>,
}));

const PAGE = "/dashboard/simulate/agent-definitions";
const AGENTS = "/dashboard/agents/connected";
const urls = endpoints.agentDefinitions;

const fails = (statusCode) => () => Promise.reject({ statusCode });
let answers;

function open(agentId) {
  window.history.pushState({}, "", `${PAGE}/${agentId}`);
  render(
    <>
      <Link to={`${PAGE}/agent-1`}>Open agent 1</Link>
      <Routes>
        <Route
          path={`${PAGE}/:agentDefinitionId`}
          element={<AgentDetailsView />}
        />
        <Route path={AGENTS} element={<div>Agents list</div>} />
      </Routes>
    </>,
  );
}

const button = (name) => screen.queryByRole("button", { name });
const prompt = () => screen.findByLabelText(/Prompt\/Chains/);

beforeEach(() => {
  answers = {
    [urls.list]: async () => ({ total_pages: 1, results: [] }),
    [urls.detail("agent-1")]: async () => ({
      id: "agent-1",
      agent_name: "Support agent",
      connected: false,
    }),
    [urls.versions("agent-1")]: async () => ({
      results: [
        {
          id: "v1",
          version_number: 1,
          version_name_display: "v1",
          is_latest: true,
        },
      ],
      next: null,
      current_page: 1,
    }),
    [urls.versionDetail("agent-1", "v1")]: async () => ({
      id: "v1",
      agent_kind: "source",
      configuration_snapshot: {
        agent_name: "Support agent",
        agent_type: "text",
        languages: ["en"],
        description: "Answer billing questions",
        inbound: true,
        commit_message: "",
      },
    }),
    [urls.detail("gone")]: fails(404),
    [urls.versions("gone")]: fails(404),
  };
  vi.mocked(axios.get)
    .mockReset()
    .mockImplementation(async (url) => ({
      data: await (answers[String(url)]?.() ?? {}),
    }));
});

describe("an agent that does not exist", () => {
  it("says so, with nothing to retry or create", async () => {
    open("gone");

    expect(await screen.findByText("Agent not found")).toBeInTheDocument();
    expect(
      screen.queryByText("Could not load this agent's versions"),
    ).toBeNull();
    expect(button("Retry")).toBeNull();
    expect(button("Create new version")).toBeNull();
    expect(button("Create scenarios")).toBeNull();
    expect(screen.queryByText("Scenario help")).toBeNull();
    expect(button("Back")).toBeInTheDocument();
  });

  it("links to the agents list", async () => {
    open("gone");

    await userEvent.click(
      await screen.findByRole("link", { name: "Back to agents" }),
    );

    expect(await screen.findByText("Agents list")).toBeInTheDocument();
    expect(window.location.pathname).toBe(AGENTS);
  });

  it("gives way to an agent that does exist", async () => {
    open("gone");
    await screen.findByText("Agent not found");

    await userEvent.click(screen.getByText("Open agent 1"));

    expect(await prompt()).toHaveValue("Answer billing questions");
    expect(screen.queryByText("Agent not found")).toBeNull();
  });
});

it("still offers Retry when the server fails", async () => {
  answers[urls.detail("agent-1")] = fails(500);
  answers[urls.versions("agent-1")] = fails(500);
  open("agent-1");

  expect(
    await screen.findByText("Could not load this agent's versions"),
  ).toBeInTheDocument();
  expect(button("Retry")).toBeInTheDocument();
  expect(screen.queryByText("Agent not found")).toBeNull();
});

it("shows an agent that exists, with its versions and scenarios", async () => {
  open("agent-1");

  expect(await prompt()).toHaveValue("Answer billing questions");
  expect(button("Create new version")).toBeInTheDocument();
  expect(button("Create scenarios")).toBeInTheDocument();
  expect(screen.getByText("Scenario help")).toBeInTheDocument();
  expect(screen.queryByText("Agent not found")).toBeNull();
});

import { QueryClient } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Link, Route, Routes } from "react-router";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { agentKeys } from "src/api/agents/agentKeys";
import axios, { endpoints } from "src/utils/axios";
import { render } from "src/utils/test-utils";
import AgentDetailsView from "../AgentDetailsView";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal<typeof import("src/utils/axios")>()),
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
vi.mock("../CreateAgentScenarioHelp", () => ({ default: () => null }));
vi.mock("../CallLogs/CallLogsView", () => ({ default: () => null }));

const PAGE = "/dashboard/simulate/agent-definitions";
const urls = endpoints.agentDefinitions;
const get = vi.mocked(axios.get);

const PROMPTS: Record<string, string> = {
  "a-v1": "First prompt of agent A",
  "a-v2": "Latest prompt of agent A",
  "a-v3": "Newer prompt of agent A",
  "b-v1": "Only prompt of agent B",
};
const listed = (id: string, number: number, isLatest = false) => ({
  id,
  version_number: number,
  version_name_display: `v${number}`,
  is_latest: isLatest,
});

let versions: Record<string, ReturnType<typeof listed>[]>;
let readsHeld: boolean;

function serve(url: string) {
  if (url === urls.list) {
    return {
      total_pages: 1,
      results: [
        { id: "agent-a", agent_name: "Agent A", latest_version_id: "a-v2" },
        { id: "agent-b", agent_name: "Agent B", latest_version_id: "b-v1" },
      ],
    };
  }
  for (const agent of ["agent-a", "agent-b"]) {
    if (url === urls.versions(agent)) {
      return { results: versions[agent], next: null, current_page: 1 };
    }
    for (const [id, description] of Object.entries(PROMPTS)) {
      if (url === urls.versionDetail(agent, id)) {
        return {
          id,
          agent_kind: "source",
          configuration_snapshot: {
            agent_name: agent,
            agent_type: "text",
            languages: ["en"],
            description,
            inbound: true,
            commit_message: "",
          },
        };
      }
    }
  }
  return {};
}

const versionReads = () =>
  get.mock.calls
    .map(([url]) => String(url))
    .filter((url) => /\/versions\/[ab]-v\d\/$/.test(url));

function open(path: string) {
  window.history.pushState({}, "", `${PAGE}/${path}`);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 5000 } },
  });
  render(
    <>
      <Link to={`${PAGE}/agent-a?version=a-v2`}>Open the second version</Link>
      <Link to={`${PAGE}/agent-b`}>Open agent B</Link>
      <Routes>
        <Route
          path={`${PAGE}/:agentDefinitionId`}
          element={<AgentDetailsView />}
        />
      </Routes>
    </>,
    { queryClient },
  );
  return queryClient;
}

const switcher = (name: string) =>
  screen.findByText(name, { selector: "[role=combobox]" });
const prompt = () => screen.findByLabelText(/Prompt\/Chains/);
const promptReads = async (id: string) =>
  waitFor(async () => expect(await prompt()).toHaveValue(PROMPTS[id]));

beforeEach(() => {
  versions = {
    "agent-a": [listed("a-v2", 2, true), listed("a-v1", 1)],
    "agent-b": [listed("b-v1", 1, true)],
  };
  readsHeld = false;
  get.mockReset().mockImplementation(async (url) => {
    if (readsHeld && String(url).includes("/versions/b-v1/")) {
      await new Promise(() => {});
    }
    return { data: serve(String(url)) };
  });
});

describe("the version an agent's page shows", () => {
  it("is the latest one when the URL names none, and the URL stays as it was", async () => {
    open("agent-a");

    await promptReads("a-v2");
    expect(window.location.search).toBe("");
  });

  it("is the one in the URL", async () => {
    open("agent-a?version=a-v1");

    await promptReads("a-v1");
    expect(versionReads()).toEqual([urls.versionDetail("agent-a", "a-v1")]);
  });

  it("follows back and forward", async () => {
    open("agent-a?version=a-v1");
    await promptReads("a-v1");

    await userEvent.click(screen.getByText("Open the second version"));
    await promptReads("a-v2");

    act(() => window.history.back());
    await promptReads("a-v1");
  });

  it("changes without a new history entry when one is picked", async () => {
    open("agent-a");
    await promptReads("a-v2");
    const entries = window.history.length;

    await userEvent.click(screen.getAllByRole("radio")[1]);

    await promptReads("a-v1");
    expect(window.location.search).toBe("?version=a-v1");
    expect(window.history.length).toBe(entries);
  });

  it("stays the same, with what was typed, when a newer version appears", async () => {
    const queryClient = open("agent-a");
    await promptReads("a-v2");
    fireEvent.change(await prompt(), { target: { value: "My edit" } });

    versions["agent-a"] = [
      listed("a-v3", 3, true),
      listed("a-v2", 2),
      listed("a-v1", 1),
    ];
    await act(() =>
      queryClient.invalidateQueries({
        queryKey: agentKeys.versionList("agent-a"),
      }),
    );

    await waitFor(() => expect(screen.getAllByRole("radio")).toHaveLength(3));
    expect(await prompt()).toHaveValue("My edit");
  });
});

describe("switching agents", () => {
  it("shows the picked agent's version and none of the last agent's data meanwhile", async () => {
    open("agent-a?version=a-v1");
    await promptReads("a-v1");
    const entries = window.history.length;
    readsHeld = true;

    fireEvent.mouseDown(await switcher("Agent A"));
    await userEvent.click(
      await screen.findByRole("menuitem", { name: /Agent B/ }),
    );

    await waitFor(() =>
      expect(versionReads()).toContain(urls.versionDetail("agent-b", "b-v1")),
    );
    expect(window.location.pathname).toBe(`${PAGE}/agent-b`);
    expect(screen.queryByDisplayValue(PROMPTS["a-v1"])).toBeNull();
    expect(await switcher("Agent B")).toBeInTheDocument();
    expect(window.history.length).toBe(entries);
  });

  it("never asks for one agent's version under another agent", async () => {
    open("agent-a?version=a-v1");
    await promptReads("a-v1");

    await userEvent.click(screen.getByText("Open agent B"));
    await promptReads("b-v1");
    act(() => window.history.back());
    await promptReads("a-v1");

    expect(
      versionReads().filter((url) => {
        const [, agent, version] =
          /agent-([ab])\/versions\/([ab])-v/.exec(url) ?? [];
        return agent !== version;
      }),
    ).toEqual([]);
  });
});

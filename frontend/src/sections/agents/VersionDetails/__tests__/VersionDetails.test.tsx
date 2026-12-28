import { fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Route, Routes } from "react-router";
import { beforeEach, describe, expect, it, vi } from "vitest";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import axios, { endpoints } from "src/utils/axios";
import { render } from "src/utils/test-utils";
import AgentDetailsView from "../../AgentDetailsView";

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
vi.mock("../../CallLogs/CallLogsView", () => ({
  default: ({ versionId }: { versionId: string }) => (
    <div>Calls of {versionId}</div>
  ),
}));

const PAGE = "/dashboard/simulate/agent-definitions";
const urls = endpoints.agentDefinitions;
const get = vi.mocked(axios.get);

const version = (id: string, agentType = "text") => ({
  id,
  agent_kind: "source",
  configuration_snapshot: {
    agent_name: "Support agent",
    agent_type: agentType,
    languages: ["en"],
    description: `Prompt of ${id}`,
    inbound: true,
    commit_message: "",
  },
});
const listed = (id: string, number: number) => ({
  id,
  version_number: number,
  version_name_display: `v${number}`,
  is_latest: number === 2,
});

const NEVER = () => new Promise(() => {});
const FAILS = () => Promise.reject({ statusCode: 500, detail: "Server error" });
let answers: Record<string, () => Promise<unknown>>;

function open(search = "") {
  window.history.pushState({}, "", `${PAGE}/agent-1${search}`);
  render(
    <Routes>
      <Route
        path={`${PAGE}/:agentDefinitionId`}
        element={<AgentDetailsView />}
      />
    </Routes>,
  );
}

const prompt = () => screen.findByLabelText(/Prompt\/Chains/);
const loading = () => screen.queryByRole("status", { name: "Loading" });

beforeEach(() => {
  answers = {
    [urls.list]: async () => ({ total_pages: 1, results: [] }),
    [urls.versions("agent-1")]: async () => ({
      results: [listed("v2", 2), listed("v1", 1)],
      next: null,
      current_page: 1,
    }),
    [urls.versionDetail("agent-1", "v2")]: async () => version("v2"),
    [urls.versionDetail("agent-1", "v1")]: async () => version("v1"),
  };
  get.mockReset().mockImplementation(async (url) => ({
    data: await (answers[String(url)]?.() ?? {}),
  }));
});

describe("an agent version", () => {
  it("says it is loading until the version arrives", async () => {
    answers[urls.versionDetail("agent-1", "v2")] = NEVER;
    open();

    await screen.findByText("Version v2");
    expect(loading()).toBeInTheDocument();
    expect(screen.queryByText("Current Configuration")).toBeNull();
  });

  it("shows its saved configuration", async () => {
    open();

    expect(await prompt()).toHaveValue("Prompt of v2");
    expect(screen.getByRole("tab", { name: "Chat Logs" })).toBeInTheDocument();
    expect(loading()).toBeNull();
  });

  it("opens with empty fields when nothing was filled in", async () => {
    answers[urls.versionDetail("agent-1", "v2")] = async () => ({
      ...version("v2"),
      configuration_snapshot: { agent_type: "text" },
    });
    open();

    expect(await prompt()).toHaveValue("");
    expect(loading()).toBeNull();
  });

  it("calls a voice agent's log Call Logs, and lists that version's calls", async () => {
    answers[urls.versionDetail("agent-1", "v2")] = async () =>
      version("v2", "voice");
    open("?activeTab=CallLogs");

    expect(await screen.findByText("Calls of v2")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Call Logs" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });

  it("says the version could not be loaded, and loads it on Retry", async () => {
    answers[urls.versionDetail("agent-1", "v2")] = FAILS;
    open();

    expect(
      await screen.findByText("Could not load this version"),
    ).toBeInTheDocument();
    expect(loading()).toBeNull();

    answers[urls.versionDetail("agent-1", "v2")] = async () => version("v2");
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));

    expect(await prompt()).toHaveValue("Prompt of v2");
    expect(screen.queryByText("Could not load this version")).toBeNull();
  });

  it("still opens another version after one could not be loaded", async () => {
    answers[urls.versionDetail("agent-1", "v2")] = FAILS;
    open();
    await screen.findByText("Could not load this version");

    await userEvent.click(screen.getAllByRole("radio")[1]);

    expect(await prompt()).toHaveValue("Prompt of v1");
  });

  it("says when the list of versions could not be loaded, and loads it on Retry", async () => {
    const versionsUrl = urls.versions("agent-1");
    const list = answers[versionsUrl];
    answers[versionsUrl] = FAILS;
    open();

    expect(
      await screen.findByText("Could not load this agent's versions"),
    ).toBeInTheDocument();
    expect(loading()).toBeNull();

    answers[versionsUrl] = list;
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));

    expect(await prompt()).toHaveValue("Prompt of v2");
  });

  it("opens the version in the link even when the list could not be loaded", async () => {
    answers[urls.versions("agent-1")] = FAILS;
    open("?version=v1");

    expect(await prompt()).toHaveValue("Prompt of v1");
  });

  it("keeps a viewer from saving a change or creating a version", async () => {
    const access = (canEdit: boolean) => ({
      canCreate: canEdit,
      canEdit,
      canRun: canEdit,
      canUnlockVersion: canEdit,
    });
    vi.mocked(useSimulationAccess).mockReturnValue(access(false));
    try {
      open();
      fireEvent.change(await prompt(), { target: { value: "My edit" } });

      expect(
        await screen.findByRole("button", { name: "Save" }),
      ).toBeDisabled();
      expect(
        screen.getByRole("button", { name: "Create new version" }),
      ).toBeDisabled();
    } finally {
      vi.mocked(useSimulationAccess).mockReturnValue(access(true));
    }
  });
});

describe("the agent picker", () => {
  const agent = (id: string, name: string) => ({
    id,
    agent_name: name,
    latest_version_id: `${id}-latest`,
  });

  const openPicker = async () => {
    answers[urls.list] = async () => ({
      total_pages: 1,
      results: [
        agent("agent-1", "Support agent"),
        agent("agent-2", "Sales agent"),
        agent("agent-3", "Billing agent"),
      ],
    });
    open();
    fireEvent.mouseDown(
      await screen.findByText("Support agent", {
        selector: "[role=combobox]",
      }),
    );
    await screen.findByRole("menuitem", { name: /Sales agent/ });
  };
  const listedAgents = () =>
    screen.getAllByRole("menuitem").map((item) => item.textContent);

  it("lists only the agents whose name matches the search", async () => {
    await openPicker();
    const search = screen.getByPlaceholderText("Search Agent Definition");

    await userEvent.type(search, "sales");
    await waitFor(() => expect(listedAgents()).toEqual(["Sales agent"]));

    await userEvent.clear(search);
    await userEvent.type(search, "nobody");
    expect(await screen.findByText("No agents found")).toBeInTheDocument();
  });

  it("opens an agent with the keyboard alone", async () => {
    answers[urls.versions("agent-2")] = async () => ({
      results: [listed("agent-2-latest", 2)],
      next: null,
      current_page: 1,
    });
    answers[urls.versionDetail("agent-2", "agent-2-latest")] = async () =>
      version("agent-2-latest");
    await openPicker();
    screen.getByPlaceholderText("Search Agent Definition").focus();

    await userEvent.tab();
    await userEvent.keyboard("{ArrowDown}{Enter}");

    await waitFor(() =>
      expect(window.location.pathname).toBe(`${PAGE}/agent-2`),
    );
    expect(window.location.search).toBe("?version=agent-2-latest");
    expect(await prompt()).toHaveValue("Prompt of agent-2-latest");
  });
});

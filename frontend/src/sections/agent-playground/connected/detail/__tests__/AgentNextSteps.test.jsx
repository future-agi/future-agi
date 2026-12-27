import PropTypes from "prop-types";
import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import axios from "src/utils/axios";
import { mapAgentDetail } from "src/api/agents/agentDetail";
import {
  AGENT_ENVIRONMENTS,
  CODE_AGENT_DETAIL,
  HOSTED_AGENT_DETAIL,
} from "src/api/agents/_fixtures/agentDetail";
import AgentNextSteps from "../AgentNextSteps";
import { observeProjectPath } from "../observeProject";

const auth = { role: "Owner" };
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => auth }));

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), put: vi.fn(), post: vi.fn() },
  endpoints: {
    agentDefinitions: {
      edit: (id) => `/simulate/agent-definitions/${id}/edit/`,
    },
    project: { getCodeBlockTracer: "/tracer/project/project_sdk_code/" },
  },
}));

const projects = { current: [] };
vi.mock("src/api/project/observe-project-list", () => ({
  fetchAllObserveProjects: () => Promise.resolve(projects.current),
}));

const environments = { current: AGENT_ENVIRONMENTS };
vi.mock("src/api/simulate-environments/harnessEnvironments", () => ({
  listHarnessEnvironments: () => Promise.resolve(environments.current),
}));

const enqueueSnackbar = vi.fn();
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  useSnackbar: () => ({ enqueueSnackbar }),
}));

vi.mock("react-syntax-highlighter", () => {
  const Prism = ({ children }) => <pre>{children}</pre>;
  Prism.propTypes = { children: PropTypes.node };
  return { Prism };
});

// Mirrors /tracer/project/project_sdk_code/?project_type=observe.
const SETUP_CODE = {
  installation_guide: {
    Python: "pip install fi-instrumentation-otel",
    TypeScript: "npm install @futureagi/instrumentation",
  },
  keys: {
    Python: 'os.environ["FI_API_KEY"] = "YOUR_FI_API_KEY"',
    TypeScript: 'process.env.FI_API_KEY = "YOUR_FI_API_KEY"',
  },
  project_add_code: {
    Python: 'register(project_name="FUTURE_AGI")',
    TypeScript: 'register({ projectName: "FUTURE_AGI" })',
  },
  instruments: {},
};

const PRODUCTION = {
  id: "p-prod",
  name: "Harbor production",
  has_traces: true,
};
const WAITING = {
  id: "p-wait",
  name: "uber-voice-agent",
  has_traces: false,
};
const STAGING = {
  id: "p-stage",
  name: "Harbor staging",
  linked_agent: { id: "a-other", name: "Other bot" },
};

const codeAgent = (extra = {}) =>
  mapAgentDetail({ ...CODE_AGENT_DETAIL, ...extra });
const hostedAgent = (extra = {}) =>
  mapAgentDetail({ ...HOSTED_AGENT_DETAIL, ...extra });
const phoneAgent = (extra = {}) =>
  mapAgentDetail({
    ...HOSTED_AGENT_DETAIL,
    agent_kind: "endpoint",
    source: "phone",
    provider: "others",
    ...extra,
  });

let currentLocation;
const LocationProbe = () => {
  currentLocation = useLocation();
  return null;
};

const renderCard = (agent, search = "") =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({
          defaultOptions: {
            queries: { retry: false },
            mutations: { retry: false },
          },
        })
      }
    >
      <MemoryRouter
        initialEntries={[
          `/dashboard/agents/connected/${agent.id}/overview${search}`,
        ]}
      >
        <Routes>
          <Route
            path="/dashboard/agents/connected/:agentId/overview"
            element={<AgentNextSteps agent={agent} />}
          />
          <Route path="*" element={null} />
        </Routes>
        <LocationProbe />
      </MemoryRouter>
    </QueryClientProvider>,
  );

const traces = () => screen.getByTestId("next-step-traces");
const environment = () => screen.getByTestId("next-step-environment");
const NO_ENVIRONMENTS = { ...AGENT_ENVIRONMENTS, count: 0, results: [] };
const findBuild = () =>
  within(environment()).findByRole("button", { name: "Build environment" });

const confirmIn = async (name) => {
  const dialog = await screen.findByRole("dialog");
  fireEvent.click(within(dialog).getByRole("button", { name }));
  return dialog;
};

beforeEach(() => {
  localStorage.clear();
  auth.role = "Owner";
  projects.current = [
    { id: PRODUCTION.id, name: PRODUCTION.name, linked_agent: null },
    STAGING,
  ];
  environments.current = AGENT_ENVIRONMENTS;
  enqueueSnackbar.mockReset();
  axios.get.mockReset();
  axios.put.mockReset();
  axios.get.mockResolvedValue({ data: { result: SETUP_CODE } });
});

describe("observeProjectPath", () => {
  it("opens the project's tracing page", () => {
    expect(observeProjectPath("p-prod")).toBe(
      "/dashboard/observe/p-prod/llm-tracing",
    );
  });
});

describe("AgentNextSteps", () => {
  it("keeps Build environment enabled when unlinked while showing Link a tracing project and preventing Hide", async () => {
    environments.current = NO_ENVIRONMENTS;
    renderCard(codeAgent({ environment_count: 0, observe_project: null }));
    expect(screen.getByText("Next steps")).toBeInTheDocument();
    expect(
      screen.getByText("Do either first; the other is here when you need it."),
    ).toBeInTheDocument();
    expect(screen.getByTestId("next-steps-needed-gate")).toHaveTextContent(
      "Needed for Error Feed and real-call tracing · 1 left",
    );
    expect(traces()).toHaveTextContent(
      "No tracing project yet. Link the project its traces land in, or create one.",
    );
    expect(environment()).not.toHaveTextContent(
      "After its tracing project is linked",
    );
    expect(await findBuild()).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Hide" })).toBeNull();
  });

  it("enables Build environment once linked even while waiting for the first trace (has_traces === false)", async () => {
    environments.current = NO_ENVIRONMENTS;
    renderCard(codeAgent({ environment_count: 0, observe_project: WAITING }));
    expect(screen.queryByTestId("next-steps-needed-gate")).toBeNull();
    expect(traces()).toHaveTextContent("waiting for its first trace");
    expect(traces()).toHaveTextContent("Add traceAI to its code.");
    expect(await findBuild()).toBeEnabled();
    expect(screen.getByRole("button", { name: "Hide" })).toBeInTheDocument();
  });

  it("uses endpoint setup copy for an endpoint agent waiting for its first trace", () => {
    renderCard(
      phoneAgent({
        source: "livekit",
        provider: "livekit",
        environment_count: 0,
        observe_project: WAITING,
      }),
    );
    expect(traces()).toHaveTextContent("Add traceAI where it runs.");
  });

  it.each([
    ["unlinked", null],
    ["linked", WAITING],
  ])(
    "shows a %s phone agent no tracing step and lets it build",
    async (_state, project) => {
      environments.current = NO_ENVIRONMENTS;
      renderCard(
        phoneAgent({ environment_count: 0, observe_project: project }),
        "?setup=tracing",
      );
      expect(screen.queryByTestId("next-step-traces")).toBeNull();
      expect(screen.queryByTestId("next-steps-needed-gate")).toBeNull();
      expect(screen.queryByText(/tracing project/i)).toBeNull();
      expect(screen.queryByRole("button", { name: /^Link/ })).toBeNull();
      expect(await findBuild()).toBeEnabled();
    },
  );

  it("opens inline LinkTracingProjectPanel, creates a default tracing project, and transitions into 6-lang Set up tracing", async () => {
    axios.put.mockResolvedValue({
      data: {
        observe_project: { id: "p-created", name: "uber-voice-agent" },
      },
    });
    renderCard(codeAgent({ environment_count: 0, observe_project: null }));

    fireEvent.click(
      within(traces()).getByRole("button", { name: "Link a tracing project" }),
    );
    const panel = screen.getByTestId("link-tracing-project-panel");
    expect(panel).toHaveTextContent("Create a new project");
    expect(panel).toHaveTextContent("Use an existing project");
    // 6-language auto-tracer steps are visible immediately when creating a project, with NO Listen for traces
    expect(screen.getByTestId("send-traces-setup")).toHaveTextContent(
      "fi-instrument",
    );
    expect(screen.queryByText(/Listen for traces/i)).toBeNull();

    fireEvent.click(
      within(panel).getByRole("button", { name: "Save project" }),
    );

    await waitFor(() =>
      expect(axios.put).toHaveBeenCalledWith(
        `/simulate/agent-definitions/${CODE_AGENT_DETAIL.id}/edit/`,
        {
          reserve_project: true,
          production_project_name: "uber-voice-agent",
        },
      ),
    );
  });

  it("handles 409 project_already_linked move confirmation and active_poller hard block inline", async () => {
    axios.put
      .mockRejectedValueOnce({
        statusCode: 409,
        code: "project_already_linked",
        linked_agent: { id: "a-other", name: "Other bot" },
        active_poller: false,
      })
      .mockRejectedValueOnce({
        statusCode: 409,
        code: "project_already_linked",
        linked_agent: { id: "a-live", name: "Vapi live" },
        active_poller: true,
        message: "Vapi live is actively pulling calls into this project.",
      });
    renderCard(codeAgent({ observe_project: null }));

    fireEvent.click(
      within(traces()).getByRole("button", { name: "Link a tracing project" }),
    );
    const panel = screen.getByTestId("link-tracing-project-panel");
    fireEvent.click(
      within(panel).getByRole("radio", {
        name: /Use an existing project/i,
      }),
    );
    const picker = within(panel).getByPlaceholderText(
      "Choose a tracing project",
    );
    fireEvent.mouseDown(picker);
    fireEvent.click(await screen.findByText("Harbor staging"));

    expect(
      screen.getByTestId("observe-project-move-warning"),
    ).toHaveTextContent(
      "Other bot uses Harbor staging. Taking one moves it here, and that agent needs a new one.",
    );

    fireEvent.click(
      within(panel).getByRole("button", { name: "Move Harbor staging here" }),
    );
    const moveBanner = await screen.findByTestId(
      "project-conflict-move-warning",
    );
    expect(moveBanner).toHaveTextContent("Other bot");

    fireEvent.click(
      within(moveBanner).getByRole("button", { name: "Move project here" }),
    );
    await waitFor(() =>
      expect(axios.put).toHaveBeenLastCalledWith(
        `/simulate/agent-definitions/${CODE_AGENT_DETAIL.id}/edit/`,
        { production_project_id: "p-stage", confirm_move: true },
      ),
    );
    const hardBlock = await screen.findByTestId(
      "project-conflict-active-poller",
    );
    expect(hardBlock).toHaveTextContent(
      "Vapi live is actively pulling calls into this project.",
    );
    expect(
      within(hardBlock).queryByRole("button", { name: "Move project here" }),
    ).toBeNull();
  });

  it("auto-opens Set up tracing when ?setup=tracing is present, strips the query param, and allows Hide afterwards", () => {
    localStorage.setItem(`agent.nextSteps.hidden.${CODE_AGENT_DETAIL.id}`, "1");
    renderCard(codeAgent({ observe_project: WAITING }), "?setup=tracing");
    expect(screen.getByTestId("send-traces-setup")).toBeInTheDocument();
    expect(screen.getByTestId("send-traces-setup")).toHaveTextContent(
      "uber-voice-agent",
    );
    expect(currentLocation.search).toBe("");

    fireEvent.click(screen.getByRole("button", { name: "Hide" }));
    expect(screen.queryByTestId("next-step-traces")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Show next steps" }),
    ).toBeInTheDocument();
  });

  it("does not open code auto-tracer setup on ?setup=tracing for a linked hosted Vapi/Retell agent", () => {
    renderCard(
      hostedAgent({
        observe_project: PRODUCTION,
        observability_enabled: false,
      }),
      "?setup=tracing",
    );
    expect(screen.queryByTestId("send-traces-setup")).toBeNull();
    expect(currentLocation.search).toBe("");
  });

  it("opens the choice of a project on ?setup=project, also where one is linked", () => {
    renderCard(codeAgent({ observe_project: PRODUCTION }), "?setup=project");
    expect(screen.getByTestId("link-tracing-project-panel")).toHaveTextContent(
      "Change tracing project",
    );
    expect(screen.queryByTestId("send-traces-setup")).toBeNull();
    expect(currentLocation.search).toBe("");
  });

  it.each([
    ["none", null],
    ["another project", PRODUCTION],
  ])(
    "opens on the project the page was asked to link, for an agent that has %s",
    async (_, linked) => {
      axios.put.mockResolvedValue({ data: { message: "ok" } });
      renderCard(
        codeAgent({ observe_project: linked }),
        "?setup=project&projectId=p-support&projectName=support-agent",
      );
      const panel = screen.getByTestId("link-tracing-project-panel");
      expect(
        within(panel).getByRole("radio", { name: /Use an existing project/ }),
      ).toBeChecked();
      expect(
        within(panel).getByPlaceholderText("Choose a tracing project"),
      ).toHaveValue("support-agent");
      expect(currentLocation.search).toBe("");

      fireEvent.click(
        within(panel).getByRole("button", { name: "Save project" }),
      );
      await waitFor(() =>
        expect(axios.put).toHaveBeenCalledWith(
          `/simulate/agent-definitions/${CODE_AGENT_DETAIL.id}/edit/`,
          expect.objectContaining({ production_project_id: "p-support" }),
        ),
      );
    },
  );

  it("can be hidden in localStorage once linked and restored with Show next steps", () => {
    renderCard(codeAgent({ observe_project: PRODUCTION }));
    fireEvent.click(screen.getByRole("button", { name: "Hide" }));
    expect(
      localStorage.getItem(`agent.nextSteps.hidden.${CODE_AGENT_DETAIL.id}`),
    ).toBe("1");
    expect(screen.queryByTestId("next-step-traces")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Show next steps" }));
    expect(screen.getByTestId("next-step-traces")).toBeInTheDocument();
    expect(
      localStorage.getItem(`agent.nextSteps.hidden.${CODE_AGENT_DETAIL.id}`),
    ).toBeNull();
  });

  it("keeps one primary button: the first step still to do", async () => {
    const primaries = (container) =>
      [...container.querySelectorAll("button.MuiButton-contained")].map(
        (b) => b.textContent,
      );
    const first = renderCard(
      codeAgent({ environment_count: 0, observe_project: null }),
    );
    expect(primaries(first.container)).toEqual(["Link a tracing project"]);
    first.unmount();

    environments.current = NO_ENVIRONMENTS;
    const second = renderCard(
      codeAgent({ environment_count: 0, observe_project: PRODUCTION }),
    );
    await findBuild();
    expect(primaries(second.container)).toEqual(["Build environment"]);
    second.unmount();

    environments.current = AGENT_ENVIRONMENTS;
    const third = renderCard(
      codeAgent({ environment_count: 1, observe_project: PRODUCTION }),
    );
    await within(environment()).findByText("ride-voice-agent +1 more");
    expect(primaries(third.container)).toEqual([]);
  });

  it("once linked with traces, names the project, marks the step done, and confirms before unlinking", async () => {
    axios.put.mockResolvedValue({ data: { message: "ok" } });
    renderCard(codeAgent({ observe_project: PRODUCTION }));
    expect(traces()).toHaveTextContent("Harbor production");
    expect(traces()).toHaveTextContent("Done");
    expect(traces()).toHaveTextContent("Error Feed watches its real calls");
    expect(
      within(traces()).getByRole("link", { name: "Open in Observe" }),
    ).toHaveAttribute("href", "/dashboard/observe/p-prod/llm-tracing");

    fireEvent.click(within(traces()).getByRole("button", { name: "Unlink" }));
    expect(axios.put).not.toHaveBeenCalled();
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText("Unlink Harbor production?"),
    ).toBeInTheDocument();
    await confirmIn("Unlink");
    await waitFor(() =>
      expect(axios.put).toHaveBeenCalledWith(
        `/simulate/agent-definitions/${CODE_AGENT_DETAIL.id}/edit/`,
        { production_project_id: null },
      ),
    );
  });

  it("handles hosted agents with linked project + observability OFF and ON", async () => {
    axios.put.mockResolvedValue({ data: { message: "ok" } });
    environments.current = NO_ENVIRONMENTS;
    const offView = renderCard(
      hostedAgent({
        observe_project: PRODUCTION,
        observability_enabled: false,
      }),
    );
    expect(traces()).toHaveTextContent(
      "Linked to Harbor production — its Vapi calls come in once observability is on.",
    );
    expect(await findBuild()).toBeEnabled();
    fireEvent.click(
      within(traces()).getByRole("button", { name: "Turn on observability" }),
    );
    await waitFor(() =>
      expect(axios.put).toHaveBeenCalledWith(
        `/simulate/agent-definitions/${HOSTED_AGENT_DETAIL.id}/edit/`,
        { observability_enabled: true },
      ),
    );
    offView.unmount();

    renderCard(
      hostedAgent({ observe_project: PRODUCTION, observability_enabled: true }),
    );
    expect(traces()).toHaveTextContent("its Vapi calls are pulled in");
    expect(within(traces()).queryByText("Unlink")).toBeNull();
    fireEvent.click(within(traces()).getByRole("button", { name: "Turn off" }));
    expect(axios.put).toHaveBeenCalledTimes(1);
    await confirmIn("Turn off");
    await waitFor(() =>
      expect(axios.put).toHaveBeenLastCalledWith(
        `/simulate/agent-definitions/${HOSTED_AGENT_DETAIL.id}/edit/`,
        { observability_enabled: false },
      ),
    );
  });

  it("names existing environments and navigates to the Environments tab", async () => {
    renderCard(
      codeAgent({ environment_count: 2, observe_project: PRODUCTION }),
    );
    expect(
      await within(environment()).findByText("ride-voice-agent +1 more"),
    ).toBeInTheDocument();
    fireEvent.click(
      within(environment()).getByRole("button", { name: "View environments" }),
    );
    expect(currentLocation.pathname).toBe(
      `/dashboard/agents/connected/${CODE_AGENT_DETAIL.id}/environments`,
    );
  });

  it("does not mark simulation done while every environment is awaiting approval", async () => {
    environments.current = {
      results: ["e1", "e2", "e3"].map((id) => ({
        id,
        name: id,
        stage: "awaiting_approval",
        status: "awaiting_approval",
        agent_version: null,
        last_run: null,
      })),
    };
    const { container } = renderCard(
      codeAgent({ environment_count: 3, observe_project: PRODUCTION }),
    );
    expect(
      await within(environment()).findByText("3 environments not ready yet"),
    ).toBeInTheDocument();
    expect(environment()).not.toHaveTextContent("Done");
    expect(
      within(environment()).queryByRole("button", {
        name: "Build environment",
      }),
    ).toBeNull();
    expect(
      container.querySelectorAll("button.MuiButton-contained"),
    ).toHaveLength(0);
    fireEvent.click(
      within(environment()).getByRole("button", {
        name: "Review environments",
      }),
    );
    expect(currentLocation.pathname).toBe(
      `/dashboard/agents/connected/${CODE_AGENT_DETAIL.id}/environments`,
    );
  });

  it("keeps Build environment for an agent whose only environments failed, were cancelled or expired", async () => {
    environments.current = {
      results: [
        ["e1", "failed"],
        ["e2", "cancelled"],
        ["e3", "expired"],
      ].map(([id, status]) => ({
        id,
        name: id,
        stage: status,
        status,
        agent_version: null,
        last_run: null,
      })),
    };
    const { container } = renderCard(
      codeAgent({ environment_count: 3, observe_project: PRODUCTION }),
    );
    expect(await findBuild()).toBeEnabled();
    expect(environment()).toHaveTextContent("Build an environment");
    expect(environment()).not.toHaveTextContent("Done");
    expect(environment()).not.toHaveTextContent("not ready yet");
    expect(
      [...container.querySelectorAll("button.MuiButton-contained")].map(
        (b) => b.textContent,
      ),
    ).toEqual(["Build environment"]);
  });

  it("shows a skeleton, not Done or Build environment, while the environments list loads", () => {
    environments.current = new Promise(() => {});
    const { container } = renderCard(
      codeAgent({ environment_count: 2, observe_project: PRODUCTION }),
    );
    expect(
      within(environment()).getByTestId("next-step-environment-loading"),
    ).toBeInTheDocument();
    expect(environment()).not.toHaveTextContent("Done");
    expect(within(environment()).queryAllByRole("button")).toHaveLength(0);
    expect(
      container.querySelectorAll("button.MuiButton-contained"),
    ).toHaveLength(0);
  });

  it("goes by the agent's own count when the environments list cannot be read", async () => {
    const failed = Promise.reject(new Error("503"));
    failed.catch(() => {});
    environments.current = failed;
    const { unmount } = renderCard(
      codeAgent({ environment_count: 2, observe_project: PRODUCTION }),
    );
    expect(
      await within(environment()).findByText("2 environments"),
    ).toBeInTheDocument();
    expect(
      within(environment()).getByRole("button", { name: "View environments" }),
    ).toBeEnabled();
    unmount();

    renderCard(
      codeAgent({ environment_count: 0, observe_project: PRODUCTION }),
    );
    expect(await findBuild()).toBeEnabled();
  });

  it("blocks viewers from linking, changing, unlinking, or building while still letting them read Set up tracing", async () => {
    auth.role = "workspace_viewer";
    environments.current = NO_ENVIRONMENTS;
    const first = renderCard(
      codeAgent({ environment_count: 0, observe_project: null }),
    );
    expect(
      within(traces()).getByRole("button", { name: "Link a tracing project" }),
    ).toBeDisabled();
    expect(await findBuild()).toBeDisabled();
    first.unmount();

    renderCard(codeAgent({ observe_project: WAITING }));
    expect(
      within(traces()).getByRole("button", { name: "Change project" }),
    ).toBeDisabled();
    expect(
      within(traces()).getByRole("button", { name: "Set up tracing" }),
    ).toBeEnabled();
  });

  it("threads agent.tracingSetup entry and packages through LinkTracingProjectPanel", () => {
    renderCard(
      codeAgent({
        observe_project: WAITING,
        tracing_setup: {
          entry: "agents/support.py",
          instrumentor_packages: ["traceAI-langchain", "traceAI-anthropic"],
          github_write_access: false,
          github_app_configured: true,
        },
      }),
    );

    fireEvent.click(
      within(traces()).getByRole("button", { name: "Set up tracing" }),
    );
    const setup = screen.getByTestId("send-traces-setup");
    expect(setup).toHaveTextContent(
      'pip install -U "fi-instrumentation-otel>=1.5.0" traceAI-langchain traceAI-anthropic',
    );
    expect(setup).toHaveTextContent("fi-instrument python agents/support.py");
  });

  it("disables observability and project link actions for environment-managed agents", () => {
    renderCard(
      hostedAgent({
        observe_project: null,
        managed_by_environment: true,
      }),
    );

    expect(
      within(traces()).getByRole("button", { name: "Link a tracing project" }),
    ).toBeDisabled();
    expect(
      within(traces()).getByRole("button", { name: "Turn on observability" }),
    ).toBeDisabled();
  });
});

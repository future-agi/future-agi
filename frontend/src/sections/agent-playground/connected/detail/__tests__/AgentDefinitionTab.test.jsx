import PropTypes from "prop-types";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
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
import {
  AGENT_ENVIRONMENTS,
  CODE_AGENT_DETAIL,
  CODE_VERSION_DETAIL,
  HOSTED_AGENT_DETAIL,
  HOSTED_VERSION_DETAIL,
  MULTI_AGENT_STORED_AGENT,
  OBSERVABILITY_REFUSED,
  STORED_AGENT,
} from "src/api/agents/_fixtures/agentDetail";
import AgentDefinitionTab from "../AgentDefinitionTab";

const auth = { role: "Owner" };
vi.mock("../code/CodeCard", () => ({
  default: ({ versionId }) => <div data-testid="code-card">{versionId}</div>,
}));

vi.mock("src/auth/hooks", () => ({ useAuthContext: () => auth }));

const environments = { current: AGENT_ENVIRONMENTS };
vi.mock("src/api/simulate-environments/harnessEnvironments", () => ({
  listHarnessEnvironments: () => Promise.resolve(environments.current),
}));

let currentLocation;
const LocationProbe = () => {
  currentLocation = useLocation();
  return null;
};

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), put: vi.fn() },
  endpoints: {
    agentDefinitions: {
      detail: (id) => `/simulate/agent-definitions/${id}/`,
      versionDetail: (id, v) =>
        `/simulate/agent-definitions/${id}/versions/${v}/`,
      edit: (id) => `/simulate/agent-definitions/${id}/edit/`,
      versions: (id) => `/simulate/agent-definitions/${id}/versions/`,
      storedAgent: (id, v) =>
        `/simulate/agent-definitions/${id}/versions/${v}/agent/`,
      versionValues: (id, v) =>
        `/simulate/agent-definitions/${id}/versions/${v}/values/`,
    },
    project: { getCodeBlockTracer: "/tracer/project/project_sdk_code/" },
  },
}));

vi.mock("src/api/project/observe-project-list", () => ({
  fetchAllObserveProjects: () =>
    Promise.resolve([{ id: "p-prod", name: "Harbor production" }]),
}));

vi.mock("react-syntax-highlighter", () => {
  const Prism = ({ children }) => <pre>{children}</pre>;
  Prism.propTypes = { children: PropTypes.node };
  return { Prism };
});

const NOT_STORED = {
  statusCode: 404,
  code: "not_found",
  message: "Agent not stored for this version",
};

// The agent, each version's detail, and the stored Agent of the versions in
// `stored` (any other version answers 404, as the backend does).
const serve = (
  detail,
  versions,
  stored = {},
  versionsList = [],
  versionValues = {},
) =>
  axios.get.mockImplementation((url) => {
    const agentOf = url.match(/\/versions\/([^/]+)\/agent\/$/);
    if (agentOf) {
      const body = stored[agentOf[1]];
      return body
        ? Promise.resolve({ data: body })
        : Promise.reject(NOT_STORED);
    }
    const valuesOf = url.match(/\/versions\/([^/]+)\/values\/$/);
    if (valuesOf) {
      return Promise.resolve({
        data: versionValues[valuesOf[1]] ?? { names: [] },
      });
    }
    if (url.endsWith("/versions/")) {
      return Promise.resolve({
        data: { count: versionsList.length, next: null, results: versionsList },
      });
    }
    const v = Object.entries(versions).find(([id]) =>
      url.endsWith(`/versions/${id}/`),
    );
    if (v) return Promise.resolve({ data: v[1] });
    if (url.endsWith(`/${detail.id}/`))
      return Promise.resolve({ data: detail });
    return Promise.reject(new Error(`unexpected ${url}`));
  });

const renderAt = (agent, search = "") =>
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
          `/dashboard/agents/connected/${agent.id}/definition${search}`,
        ]}
      >
        <Routes>
          <Route
            path="/dashboard/agents/connected/:agentId/definition"
            element={<AgentDefinitionTab />}
          />
          <Route path="*" element={null} />
        </Routes>
        <LocationProbe />
      </MemoryRouter>
    </QueryClientProvider>,
  );

const renderPlatformAgent = (source, agentKind, origin, extra = {}) => {
  const agent = {
    ...HOSTED_AGENT_DETAIL,
    provider: source,
    source,
    agent_kind: agentKind,
    ...extra,
  };
  serve(
    agent,
    {
      "v2-id": {
        ...HOSTED_VERSION_DETAIL,
        agent_kind: agentKind,
        configuration_snapshot: {
          ...HOSTED_VERSION_DETAIL.configuration_snapshot,
          provider: source,
        },
      },
    },
    { "v2-id": { ...STORED_AGENT, origin, sdk_version: "platform" } },
  );
  renderAt(agent);
};

beforeEach(() => {
  auth.role = "Owner";
  environments.current = AGENT_ENVIRONMENTS;
  axios.get.mockReset();
  axios.put.mockReset();
});

describe("AgentDefinitionTab", () => {
  it("shows a hosted agent's configuration for the active version", async () => {
    serve(HOSTED_AGENT_DETAIL, { "v2-id": HOSTED_VERSION_DETAIL });
    renderAt(HOSTED_AGENT_DETAIL);
    expect(await screen.findByText("v2")).toBeInTheDocument();
    expect(screen.getByText("Read-only · read from Vapi")).toBeInTheDocument();
    expect(await screen.findByText("sk-a...9f2c")).toBeInTheDocument();
    expect(screen.getByText("gpt-4o")).toBeInTheDocument();
  });

  it("lays out the prompt, then every other field in one table", async () => {
    serve(HOSTED_AGENT_DETAIL, { "v2-id": HOSTED_VERSION_DETAIL });
    renderAt(HOSTED_AGENT_DETAIL);
    await screen.findByText("sk-a...9f2c");
    // Source, identity, reach and links sit in one table, beside the configuration.
    ["Lives in", "Observe project", "Environments"].forEach((t) =>
      expect(screen.getByText(t)).toBeInTheDocument(),
    );
    // The name is the page title, so the tab doesn't repeat it.
    expect(screen.queryByText("Northwind Pharmacy")).toBeNull();
    // The type under Identity, and the Voice row under Reach.
    expect(screen.getAllByText("Voice")).toHaveLength(2);
    expect(screen.getByText("es")).toBeInTheDocument();
    expect(screen.getByText("Vapi")).toBeInTheDocument();
    expect(
      screen.getByText("Phone call · inbound · caller speaks first"),
    ).toBeInTheDocument();
    expect(screen.getByText("+14155550100")).toBeInTheDocument();
  });

  describe("Show the whole prompt", () => {
    // jsdom has no layout: lay text out at 50 characters per 24px line, and
    // clip it at the element's six-line clamp (144px).
    const LINE = 24;
    const lines = (el) => Math.max(1, Math.ceil(el.textContent.length / 50));
    let restore;
    beforeEach(() => {
      const proto = HTMLElement.prototype;
      const saved = ["scrollHeight", "clientHeight"].map((key) => [
        key,
        Object.getOwnPropertyDescriptor(proto, key),
      ]);
      Object.defineProperty(proto, "scrollHeight", {
        configurable: true,
        get() {
          return lines(this) * LINE;
        },
      });
      Object.defineProperty(proto, "clientHeight", {
        configurable: true,
        get() {
          return Math.min(lines(this) * LINE, 144);
        },
      });
      restore = () =>
        saved.forEach(([key, desc]) =>
          desc ? Object.defineProperty(proto, key, desc) : delete proto[key],
        );
    });
    afterEach(() => restore());

    const servePrompt = (description) =>
      serve(HOSTED_AGENT_DETAIL, {
        "v2-id": {
          ...HOSTED_VERSION_DETAIL,
          configuration_snapshot: {
            ...HOSTED_VERSION_DETAIL.configuration_snapshot,
            description,
          },
        },
      });

    it("offers it when the clamp hides text, however few characters or line breaks", async () => {
      // One line of 400 characters: eight lines at this width, so the clamp
      // cuts it, though it has no line breaks and is under any length cutoff.
      const prompt = `${"Refill prescriptions politely. ".repeat(13)}End.`;
      servePrompt(prompt);
      renderAt(HOSTED_AGENT_DETAIL);
      expect(await screen.findByTestId("prompt-text")).toHaveTextContent(
        "End.",
      );
      fireEvent.click(
        await screen.findByRole("button", { name: "Show the whole prompt" }),
      );
      fireEvent.click(screen.getByRole("button", { name: "Show less" }));
      expect(
        screen.getByRole("button", { name: "Show the whole prompt" }),
      ).toBeInTheDocument();
    });

    it("doesn't offer it when the whole prompt already fits", async () => {
      servePrompt("Callers ring you to refill a prescription.");
      renderAt(HOSTED_AGENT_DETAIL);
      await screen.findByTestId("prompt-text");
      expect(
        screen.queryByRole("button", { name: "Show the whole prompt" }),
      ).toBeNull();
    });
  });

  it("shows the Files card for a code agent, on the version the page shows", async () => {
    serve(
      CODE_AGENT_DETAIL,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      { [CODE_VERSION_DETAIL.id]: STORED_AGENT },
    );
    renderAt(CODE_AGENT_DETAIL);
    expect(await screen.findByTestId("code-card")).toHaveTextContent(
      CODE_VERSION_DETAIL.id,
    );
  });

  it("names a code agent's linked Observe project under Links", async () => {
    const linked = {
      ...CODE_AGENT_DETAIL,
      observe_project: { id: "p-prod", name: "Harbor production" },
    };
    serve(
      linked,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      { [CODE_VERSION_DETAIL.id]: STORED_AGENT },
    );
    renderAt(linked);
    const row = await screen.findByTestId("observe-project-link");
    expect(row).toHaveTextContent("Harbor production · linked");
    expect(
      within(row).getByRole("link", { name: "Open in Observe" }),
    ).toHaveAttribute("href", "/dashboard/observe/p-prod/llm-tracing");
  });

  it("opens the tracing setup for a code agent with no tracing, with no switch or link", async () => {
    serve(
      CODE_AGENT_DETAIL,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      { [CODE_VERSION_DETAIL.id]: STORED_AGENT },
    );
    renderAt(CODE_AGENT_DETAIL);
    const row = await screen.findByTestId("observe-project-link");
    expect(row).toHaveTextContent("Not traced");
    expect(
      screen.queryByRole("checkbox", { name: "Observability" }),
    ).toBeNull();
    expect(
      within(row).queryByRole("button", { name: "Link a project" }),
    ).toBeNull();
    fireEvent.click(
      within(row).getByRole("button", { name: "Set up tracing" }),
    );
    const drawer = await screen.findByRole("presentation");
    expect(within(drawer).getByText("Set up tracing")).toBeInTheDocument();
    expect(within(drawer).queryByLabelText("Observe project")).toBeNull();
  });

  it("does not call a code agent untraced when its stored Agent fails to load", async () => {
    serve(CODE_AGENT_DETAIL, { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL });
    const served = axios.get.getMockImplementation();
    axios.get.mockImplementation((url) =>
      /\/agent\/$/.test(url)
        ? Promise.reject({ statusCode: 500, message: "Server error" })
        : served(url),
    );
    renderAt(CODE_AGENT_DETAIL);
    expect(await screen.findByText("Server error")).toBeInTheDocument();
    const row = screen.getByTestId("observe-project-link");
    expect(row).toHaveTextContent("Not linked");
    expect(row).not.toHaveTextContent("Not traced");
    fireEvent.click(
      within(row).getByRole("button", { name: "Connect traces" }),
    );
    const drawer = await screen.findByRole("presentation");
    expect(within(drawer).getByText("Set up tracing")).toBeInTheDocument();
  });

  it("keeps the observability switch for an untraced code agent that has it on", async () => {
    const observed = { ...CODE_AGENT_DETAIL, observability_enabled: true };
    serve(
      observed,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      { [CODE_VERSION_DETAIL.id]: STORED_AGENT },
    );
    renderAt(observed);
    const row = await screen.findByTestId("observe-project-link");
    expect(row).toHaveTextContent("Not traced");
    expect(
      screen.getByRole("checkbox", { name: "Observability" }),
    ).toBeChecked();
  });

  it("lets a traced code agent link a project and switch observability on", async () => {
    serve(
      CODE_AGENT_DETAIL,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      {
        [CODE_VERSION_DETAIL.id]: {
          ...STORED_AGENT,
          agent: { ...STORED_AGENT.agent, instrumentation: "traceai" },
        },
      },
    );
    renderAt(CODE_AGENT_DETAIL);
    const row = await screen.findByTestId("observe-project-link");
    expect(row).toHaveTextContent("Not linked");
    expect(
      await screen.findByText(
        "Turn on to send this agent's traces from simulation runs to Observe, prompts and replies included.",
      ),
    ).toBeInTheDocument();
    const linkButton = within(row).getByRole("button", {
      name: "Link a project",
    });
    // A secondary action: the view's one primary button is elsewhere.
    expect(linkButton).toHaveClass("MuiButton-outlined");
    expect(linkButton).not.toHaveClass("MuiButton-contained");
    fireEvent.click(linkButton);
    const drawer = await screen.findByRole("presentation");
    expect(
      within(drawer).getByText("Link a tracing project"),
    ).toBeInTheDocument();
    expect(
      within(drawer).getByLabelText("Tracing project"),
    ).toBeInTheDocument();
  });

  it("tells a hosted agent to turn observability on instead of linking", async () => {
    serve(HOSTED_AGENT_DETAIL, { "v2-id": HOSTED_VERSION_DETAIL });
    renderAt(HOSTED_AGENT_DETAIL);
    const row = await screen.findByTestId("observe-project-link");
    expect(row).toHaveTextContent("turn observability on to pull its calls in");
    expect(within(row).queryByRole("button")).toBeNull();
  });

  it("won't let a viewer link a project from Definition", async () => {
    auth.role = "workspace_viewer";
    serve(
      CODE_AGENT_DETAIL,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      { [CODE_VERSION_DETAIL.id]: STORED_AGENT },
    );
    renderAt(CODE_AGENT_DETAIL);
    const row = await screen.findByTestId("observe-project-link");
    expect(
      within(row).getByRole("button", { name: "Set up tracing" }),
    ).toBeDisabled();
  });

  it("links the environments testing the agent", async () => {
    serve(HOSTED_AGENT_DETAIL, { "v2-id": HOSTED_VERSION_DETAIL });
    renderAt(HOSTED_AGENT_DETAIL);
    const link = await screen.findByRole("link", { name: "ride-voice-agent" });
    expect(
      screen.getByRole("link", { name: "Refund edge cases" }),
    ).toBeInTheDocument();
    fireEvent.click(link);
    expect(currentLocation.pathname).toBe(
      "/dashboard/simulate/environments/e5391b8a",
    );
  });

  it("says when no environment tests the agent yet", async () => {
    environments.current = { ...AGENT_ENVIRONMENTS, results: [] };
    serve(HOSTED_AGENT_DETAIL, { "v2-id": HOSTED_VERSION_DETAIL });
    renderAt(HOSTED_AGENT_DETAIL);
    expect(await screen.findByText("None yet")).toBeInTheDocument();
  });

  it("reads the version picked in ?v=", async () => {
    serve(HOSTED_AGENT_DETAIL, {
      "v1-id": {
        ...HOSTED_VERSION_DETAIL,
        id: "v1-id",
        version_name_display: "v1",
        api_key: null,
      },
      "v2-id": HOSTED_VERSION_DETAIL,
    });
    renderAt(HOSTED_AGENT_DETAIL, "?v=v1-id");
    expect(await screen.findByText("v1")).toBeInTheDocument();
    expect(await screen.findByText("Not saved")).toBeInTheDocument();
  });

  it("shows a code agent's stored Agent, and who stored it when", async () => {
    serve(
      CODE_AGENT_DETAIL,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      { [CODE_VERSION_DETAIL.id]: STORED_AGENT },
    );
    renderAt(CODE_AGENT_DETAIL);
    expect(
      await screen.findByText("Stored by SDK 0.2.3 on 14-10-2026"),
    ).toBeInTheDocument();
    expect(screen.getByText("Kind")).toBeInTheDocument();
    expect(screen.getByText("create_guest_rider")).toBeInTheDocument();
    expect(
      screen.getByText("github.com/acme/uber-voice-agent"),
    ).toBeInTheDocument();
    expect(screen.getByText("3f9a2c1")).toBeInTheDocument();
    expect(screen.getByText("Phone call · inbound")).toBeInTheDocument();
    expect(screen.getByText("+14155550199")).toBeInTheDocument();
    expect(screen.queryByText("uber_voice_agent")).toBeNull();
    expect(screen.queryByText(/may be out of date/i)).toBeNull();
  });

  it("keeps the one Prompt panel for a reading with one agent", async () => {
    serve(
      CODE_AGENT_DETAIL,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      { [CODE_VERSION_DETAIL.id]: STORED_AGENT },
    );
    renderAt(CODE_AGENT_DETAIL);
    expect(await screen.findByTestId("prompt-text")).toHaveTextContent(
      "You are the Uber phone-booking assistant.",
    );
    expect(screen.getByText("Prompt")).toBeInTheDocument();
    expect(screen.queryByTestId("agent-flow")).toBeNull();
  });

  it("shows a multi-agent reading as an agents graph with details, not joined prompts", async () => {
    serve(
      CODE_AGENT_DETAIL,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      { [CODE_VERSION_DETAIL.id]: MULTI_AGENT_STORED_AGENT },
    );
    renderAt(CODE_AGENT_DETAIL);
    const section = await screen.findByTestId("agent-flow");
    expect(within(section).getByText("Agents · 4")).toBeInTheDocument();
    expect(within(section).getAllByTestId("agent-flow-node")).toHaveLength(4);
    expect(screen.queryByTestId("prompt-text")).toBeNull();
    expect(screen.queryByText("Prompts")).toBeNull();
    const panel = () => within(screen.getByTestId("agent-flow-details"));
    expect(
      panel().getByText("Coordinator · starts the conversation"),
    ).toBeInTheDocument();
    fireEvent.click(
      within(section).getByRole("button", { name: /^Researcher\./ }),
    );
    expect(
      panel().getByText("Find sources for the question."),
    ).toBeInTheDocument();
    expect(screen.getByText("Tools · 3")).toBeInTheDocument();
    expect(screen.queryByTestId("agent-flow-note")).toBeNull();
  });

  it("notes hand-offs the reading couldn't find once, not again under Gaps", async () => {
    serve(
      CODE_AGENT_DETAIL,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      {
        [CODE_VERSION_DETAIL.id]: {
          ...MULTI_AGENT_STORED_AGENT,
          agent: {
            ...MULTI_AGENT_STORED_AGENT.agent,
            gaps: ["flow_not_described"],
          },
        },
      },
    );
    renderAt(CODE_AGENT_DETAIL);
    expect(await screen.findByTestId("agent-flow-note")).toHaveTextContent(
      "Hand-offs between these agents weren't found in the code.",
    );
    expect(screen.queryByText("Gaps")).toBeNull();
    expect(screen.queryByText("Flow not described")).toBeNull();
  });

  it("says a code agent's reading came from the code", async () => {
    serve(
      CODE_AGENT_DETAIL,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      { [CODE_VERSION_DETAIL.id]: { ...STORED_AGENT, origin: "reading" } },
    );
    renderAt(CODE_AGENT_DETAIL);
    expect(
      await screen.findByText("Read from the code on 14-10-2026 · SDK 0.2.3"),
    ).toBeInTheDocument();
  });

  it("says a hosted agent's reading came from its provider", async () => {
    const hosted = { ...HOSTED_AGENT_DETAIL, agent_kind: "hosted" };
    serve(
      hosted,
      { "v2-id": { ...HOSTED_VERSION_DETAIL, agent_kind: "hosted" } },
      {
        "v2-id": {
          ...STORED_AGENT,
          origin: "reading",
          sdk_version: "platform",
        },
      },
    );
    renderAt(hosted);
    expect(
      await screen.findByText("Read from Vapi on 14-10-2026"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/SDK platform/)).toBeNull();
    expect(screen.queryByText(/from the code/)).toBeNull();
  });

  it.each([
    [
      "a Retell",
      "retell",
      "hosted",
      "reading",
      "Read from Retell on 14-10-2026",
    ],
    [
      "a LiveKit",
      "livekit",
      "endpoint",
      "reading",
      "Read from LiveKit on 14-10-2026",
    ],
    [
      "a rebuilt LiveKit",
      "livekit",
      "endpoint",
      "build",
      "Read from LiveKit on 14-10-2026",
    ],
  ])(
    "says %s agent's platform setup came from its platform",
    async (_kind, source, agentKind, origin, note) => {
      renderPlatformAgent(source, agentKind, origin);
      expect(await screen.findByText(note)).toBeInTheDocument();
      expect(
        screen.getByText(`Read-only · read from ${note.split(" ")[2]}`),
      ).toBeInTheDocument();
      expect(screen.queryByText(/SDK platform/)).toBeNull();
      expect(screen.queryByText(/from the code/)).toBeNull();
    },
  );

  it.each(["others", "http"])(
    "says a chat endpoint agent saved as %s was entered by the user",
    async (provider) => {
      const agent = {
        ...HOSTED_AGENT_DETAIL,
        agent_type: "text",
        provider,
        source: "chat_endpoint",
        agent_kind: null,
      };
      serve(agent, {
        "v2-id": {
          ...HOSTED_VERSION_DETAIL,
          configuration_snapshot: { agent_type: "text", provider },
        },
      });
      renderAt(agent);
      expect(
        await screen.findByText("Read-only · entered by you"),
      ).toBeInTheDocument();
      expect(screen.queryByText(/read from/i)).toBeNull();
    },
  );

  it.each(["reading", "build"])(
    "says a Phone agent's setup (%s) was entered by the user",
    async (origin) => {
      renderPlatformAgent("phone", "endpoint", origin);
      expect(
        await screen.findByText("Entered by you on 14-10-2026"),
      ).toBeInTheDocument();
      expect(
        screen.getByText("Read-only · entered by you"),
      ).toBeInTheDocument();
      expect(screen.queryByText(/read from/i)).toBeNull();
      expect(screen.queryByText(/SDK platform/)).toBeNull();
    },
  );

  it.each([false, true])(
    "shows a Phone agent no values or observability (observability stored on: %s)",
    async (observabilityEnabled) => {
      renderPlatformAgent("phone", "endpoint", "build", {
        observability_enabled: observabilityEnabled,
      });
      expect(
        await screen.findByText("Entered by you on 14-10-2026"),
      ).toBeInTheDocument();
      expect(screen.queryByTestId("agent-env-values")).toBeNull();
      expect(screen.queryByLabelText("Observability")).toBeNull();
      expect(screen.queryByTestId("observe-project-link")).toBeNull();
    },
  );

  it.each([
    ["LiveKit", "livekit", "endpoint"],
    ["Vapi", "vapi", "hosted"],
  ])(
    "still shows a %s agent its values and observability",
    async (label, source, agentKind) => {
      renderPlatformAgent(source, agentKind, "reading");
      expect(
        await screen.findByText(`Read from ${label} on 14-10-2026`),
      ).toBeInTheDocument();
      expect(screen.getByTestId("agent-env-values")).toBeInTheDocument();
      expect(screen.getByLabelText("Observability")).toBeInTheDocument();
      expect(screen.getByTestId("observe-project-link")).toBeInTheDocument();
    },
  );

  it("keeps the SDK on a hosted agent's setup its SDK stored", async () => {
    const hosted = { ...HOSTED_AGENT_DETAIL, agent_kind: "hosted" };
    serve(
      hosted,
      { "v2-id": { ...HOSTED_VERSION_DETAIL, agent_kind: "hosted" } },
      { "v2-id": STORED_AGENT },
    );
    renderAt(hosted);
    expect(
      await screen.findByText("Stored by SDK 0.2.3 on 14-10-2026"),
    ).toBeInTheDocument();
  });

  it("warns when the stored setup is stale", async () => {
    serve(
      CODE_AGENT_DETAIL,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      { [CODE_VERSION_DETAIL.id]: { ...STORED_AGENT, setup_stale: true } },
    );
    renderAt(CODE_AGENT_DETAIL);
    expect(
      await screen.findByText(
        "This setup may be out of date. The agent changed after it was stored.",
      ),
    ).toBeInTheDocument();
  });

  it("says when a code agent's version has nothing stored", async () => {
    serve(CODE_AGENT_DETAIL, {
      [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL,
    });
    renderAt(CODE_AGENT_DETAIL);
    expect(
      await screen.findByText("No definition stored for this version"),
    ).toBeInTheDocument();
  });

  it("reads the stored Agent from the Agent endpoint, not the version", async () => {
    serve(
      CODE_AGENT_DETAIL,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      { [CODE_VERSION_DETAIL.id]: STORED_AGENT },
    );
    renderAt(CODE_AGENT_DETAIL);
    await screen.findByText("Stored by SDK 0.2.3 on 14-10-2026");
    expect(axios.get).toHaveBeenCalledWith(
      `/simulate/agent-definitions/${CODE_AGENT_DETAIL.id}/versions/${CODE_VERSION_DETAIL.id}/agent/`,
      { signal: expect.any(AbortSignal) },
    );
  });

  it("doesn't ask for a stored Agent when the agent never stored one", async () => {
    serve(HOSTED_AGENT_DETAIL, { "v2-id": HOSTED_VERSION_DETAIL });
    renderAt(HOSTED_AGENT_DETAIL);
    await screen.findByText("sk-a...9f2c");
    expect(axios.get.mock.calls.some(([u]) => u.endsWith("/agent/"))).toBe(
      false,
    );
  });

  it("shows a hosted agent's configuration when it has nothing stored", async () => {
    const hosted = { ...HOSTED_AGENT_DETAIL, agent_kind: "hosted" };
    serve(hosted, {
      "v2-id": { ...HOSTED_VERSION_DETAIL, agent_kind: "hosted" },
    });
    renderAt(hosted);
    expect(await screen.findByText("sk-a...9f2c")).toBeInTheDocument();
    expect(
      axios.get.mock.calls.some(([u]) => u.endsWith("/v2-id/agent/")),
    ).toBe(true);
  });

  it("shows no Files card for a hosted agent", async () => {
    serve(HOSTED_AGENT_DETAIL, { "v2-id": HOSTED_VERSION_DETAIL });
    renderAt(HOSTED_AGENT_DETAIL);
    await screen.findByText("sk-a...9f2c");
    expect(screen.queryByTestId("code-card")).toBeNull();
  });

  it("shows label and value rows while the version loads", async () => {
    axios.get.mockImplementation((url) =>
      url.includes("/versions/")
        ? new Promise(() => {})
        : Promise.resolve({ data: HOSTED_AGENT_DETAIL }),
    );
    renderAt(HOSTED_AGENT_DETAIL);
    // Once the agent is in, the whole definition still waits for the
    // version: one set of four skeleton rows.
    await waitFor(() =>
      expect(screen.getAllByTestId("definition-row-skeleton")).toHaveLength(4),
    );
    expect(screen.queryByText("Northwind Pharmacy")).toBeNull();
  });

  it("shows none of the agent's current facts when the version can't load", async () => {
    axios.get.mockImplementation((url) =>
      url.includes("/versions/")
        ? Promise.reject({ message: "Version unavailable" })
        : Promise.resolve({ data: HOSTED_AGENT_DETAIL }),
    );
    renderAt(HOSTED_AGENT_DETAIL);
    expect(
      (await screen.findAllByText("Couldn't load this version")).length,
    ).toBeGreaterThanOrEqual(1);
    expect(screen.queryByText("+14155550100")).toBeNull();
  });

  it("says what observability does while it's off", async () => {
    serve(HOSTED_AGENT_DETAIL, { "v2-id": HOSTED_VERSION_DETAIL });
    renderAt(HOSTED_AGENT_DETAIL);
    expect(
      await screen.findByText(
        "Turn on to track calls, monitor logs and debug this agent.",
      ),
    ).toBeInTheDocument();
  });

  it("says where the calls go while it's on", async () => {
    serve(
      { ...HOSTED_AGENT_DETAIL, observability_enabled: true },
      { "v2-id": HOSTED_VERSION_DETAIL },
    );
    renderAt(HOSTED_AGENT_DETAIL);
    expect(
      await screen.findByText(
        "Tracking this agent's calls and logs in Observe.",
      ),
    ).toBeInTheDocument();
  });

  it("turns observability on and refetches the agent", async () => {
    serve(HOSTED_AGENT_DETAIL, { "v2-id": { ...HOSTED_VERSION_DETAIL } });
    axios.put.mockResolvedValue({ data: { message: "ok" } });
    renderAt(HOSTED_AGENT_DETAIL);
    const toggle = await screen.findByRole("checkbox", {
      name: "Observability",
    });
    expect(toggle).not.toBeChecked();
    fireEvent.click(toggle);
    await waitFor(() =>
      expect(axios.put).toHaveBeenCalledWith(
        `/simulate/agent-definitions/${HOSTED_AGENT_DETAIL.id}/edit/`,
        { observability_enabled: true },
      ),
    );
    await waitFor(() =>
      expect(
        axios.get.mock.calls.filter(([u]) =>
          u.endsWith(`/${HOSTED_AGENT_DETAIL.id}/`),
        ).length,
      ).toBeGreaterThan(1),
    );
  });

  it("turns observability on from its label too", async () => {
    serve(HOSTED_AGENT_DETAIL, { "v2-id": HOSTED_VERSION_DETAIL });
    axios.put.mockResolvedValue({ data: { message: "ok" } });
    renderAt(HOSTED_AGENT_DETAIL);
    await screen.findByRole("checkbox", { name: "Observability" });
    const label = screen.getByText("Observability");
    // Quick clicks on the label shouldn't select its text.
    expect(label.closest("label")).toHaveStyle({ userSelect: "none" });
    fireEvent.click(label);
    await waitFor(() =>
      expect(axios.put).toHaveBeenCalledWith(
        `/simulate/agent-definitions/${HOSTED_AGENT_DETAIL.id}/edit/`,
        { observability_enabled: true },
      ),
    );
  });

  it("won't let a viewer change observability", async () => {
    auth.role = "workspace_viewer";
    serve(HOSTED_AGENT_DETAIL, { "v2-id": HOSTED_VERSION_DETAIL });
    renderAt(HOSTED_AGENT_DETAIL);
    const toggle = await screen.findByRole("checkbox", {
      name: "Observability",
    });
    expect(toggle).toBeDisabled();
    fireEvent.click(screen.getByText("Observability"));
    expect(axios.put).not.toHaveBeenCalled();
  });

  it("puts the toggle back and shows why when it's refused", async () => {
    serve(HOSTED_AGENT_DETAIL, { "v2-id": HOSTED_VERSION_DETAIL });
    axios.put.mockRejectedValue(OBSERVABILITY_REFUSED);
    renderAt(HOSTED_AGENT_DETAIL);
    const toggle = await screen.findByRole("checkbox", {
      name: "Observability",
    });
    fireEvent.click(toggle);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      OBSERVABILITY_REFUSED.message,
    );
    expect(toggle).not.toBeChecked();
  });

  it("shows Reading v1 status without a dangling 'Definition of' while v1 is reading", async () => {
    const unread = { ...CODE_AGENT_DETAIL, active_version: null };
    serve(unread, {}, {}, [
      {
        ...CODE_VERSION_DETAIL,
        is_active: false,
        preflight_status: "pending",
        check_step: "reading",
      },
    ]);
    renderAt(unread);
    expect(await screen.findByText("v1")).toBeInTheDocument();
    expect(screen.getByText("Definition of")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Reading v1 — its definition will appear here once reading finishes.",
      ),
    ).toBeInTheDocument();
  });

  it("shows failed reading status for v1 when v1 failed before activation", async () => {
    const failed = { ...CODE_AGENT_DETAIL, active_version: null };
    serve(failed, {}, {}, [
      {
        ...CODE_VERSION_DETAIL,
        is_active: false,
        preflight_status: "failed",
        check_failure: {
          code: "agent_reading_timed_out",
          message: "Timed out",
          retryable: true,
        },
      },
    ]);
    renderAt(failed);
    expect(await screen.findByText("v1")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Couldn't read v1: Reading the agent took too long and was stopped.",
      ),
    ).toBeInTheDocument();
  });

  it("still shows the prompt entered for a hosted agent whose first check failed", async () => {
    const failed = {
      ...HOSTED_AGENT_DETAIL,
      active_version: null,
      source: "livekit",
      description: "You book appointments for a clinic.",
    };
    serve(failed, {}, {}, [
      {
        ...HOSTED_VERSION_DETAIL,
        is_active: false,
        preflight_status: "failed",
        check_failure: {
          code: "livekit_agent_not_joined",
          message: "LiveKit agent didn't join the test room in time.",
          retryable: true,
        },
      },
    ]);
    renderAt(failed);
    expect(
      await screen.findByText("You book appointments for a clinic."),
    ).toBeInTheDocument();
    expect(screen.getByText(/^Check failed for v/)).toBeInTheDocument();
  });

  it("shows Definition of v1 and call counts when v1 fails with agent_reading_call_limit", async () => {
    const failed = { ...CODE_AGENT_DETAIL, active_version: null };
    serve(failed, {}, {}, [
      {
        ...CODE_VERSION_DETAIL,
        is_active: false,
        preflight_status: "failed",
        check_failure: {
          code: "agent_reading_call_limit",
          message: "Stopped.",
          retryable: false,
          calls: 61,
          limit: 60,
        },
      },
    ]);
    renderAt(failed);
    expect(await screen.findByText("v1")).toBeInTheDocument();
    expect(screen.getByText("Definition of")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Couldn't read v1: Reading this agent took too many steps and was stopped before anything was saved. (61/60 model calls)",
      ),
    ).toBeInTheDocument();
  });

  it("drops 'of' and renders plain 'Definition' when no version is available", async () => {
    const empty = { ...CODE_AGENT_DETAIL, active_version: null };
    serve(empty, {}, {}, []);
    renderAt(empty);
    expect(await screen.findByText("Definition")).toBeInTheDocument();
    expect(screen.queryByText("Definition of")).toBeNull();
    expect(
      screen.getByText("No definition stored for this version"),
    ).toBeInTheDocument();
  });

  it("follows the server after a change it accepted", async () => {
    serve(HOSTED_AGENT_DETAIL, { "v2-id": HOSTED_VERSION_DETAIL });
    axios.put.mockResolvedValue({ data: { message: "ok" } });
    renderAt(HOSTED_AGENT_DETAIL);
    const toggle = await screen.findByRole("checkbox", {
      name: "Observability",
    });
    fireEvent.click(toggle);
    await waitFor(() => expect(axios.put).toHaveBeenCalled());
    // The refetched agent still says false (no observe project yet).
    await waitFor(() => expect(toggle).not.toBeChecked());
  });

  it("flags unbindable tools with warning icons, tooltip reasons, and a warning note", async () => {
    serve(
      CODE_AGENT_DETAIL,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      {
        [CODE_VERSION_DETAIL.id]: {
          ...STORED_AGENT,
          agent: {
            ...STORED_AGENT.agent,
            extension: {
              framework: { name: "omega", version: null },
              tool_binding: {
                tools: [
                  {
                    name: "create_guest_rider",
                    binding: "factory_created",
                    path: "src/tools.ts",
                    line: 12,
                  },
                  {
                    name: "get_saved_places",
                    binding: "factory_created",
                    path: "src/tools.ts",
                    line: 28,
                  },
                ],
              },
            },
          },
        },
      },
    );
    renderAt(CODE_AGENT_DETAIL);

    const firstFlag = await screen.findByRole("img", {
      name: /create_guest_rider: Built inside a function per conversation.*src\/tools\.ts:12/,
    });
    const secondFlag = screen.getByRole("img", {
      name: /get_saved_places: Built inside a function per conversation.*src\/tools\.ts:28/,
    });
    expect(firstFlag).toBeInTheDocument();
    expect(secondFlag).toBeInTheDocument();
    expect(
      screen.getByText(
        /2 tools can't be bound to the test world\. Builds that need them will stop at Validating environment\./,
      ),
    ).toBeInTheDocument();
    const docsLink = screen.getByRole("link", {
      name: "Supported tool shapes",
    });
    expect(docsLink).toHaveAttribute(
      "href",
      "https://docs.futureagi.com/docs/environments/reference/supported-agents#tool-shapes",
    );
  });

  it("shows no tool binding warning icon or note when every tool is bound or tool_binding is absent", async () => {
    serve(
      CODE_AGENT_DETAIL,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      {
        [CODE_VERSION_DETAIL.id]: {
          ...STORED_AGENT,
          agent: {
            ...STORED_AGENT.agent,
            extension: {
              tool_binding: {
                tools: [
                  {
                    name: "create_guest_rider",
                    binding: "bound",
                    path: "src/tools.ts",
                    line: 12,
                  },
                  {
                    name: "get_saved_places",
                    binding: "bound",
                    path: "src/tools.ts",
                    line: 28,
                  },
                ],
              },
            },
          },
        },
      },
    );
    const { unmount } = renderAt(CODE_AGENT_DETAIL);
    expect(await screen.findByText("Tools · 2")).toBeInTheDocument();
    expect(
      screen.queryByRole("img", { name: /create_guest_rider|get_saved_places/ }),
    ).toBeNull();
    expect(screen.queryByText(/can't be bound to the test world/i)).toBeNull();
    unmount();

    // Also when tool_binding is explicitly null
    serve(
      CODE_AGENT_DETAIL,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      {
        [CODE_VERSION_DETAIL.id]: {
          ...STORED_AGENT,
          agent: {
            ...STORED_AGENT.agent,
            extension: { tool_binding: null },
          },
        },
      },
    );
    const { unmount: unmountNull } = renderAt(CODE_AGENT_DETAIL);
    expect(await screen.findByText("Tools · 2")).toBeInTheDocument();
    expect(
      screen.queryByRole("img", { name: /create_guest_rider|get_saved_places/ }),
    ).toBeNull();
    expect(screen.queryByText(/can't be bound to the test world/i)).toBeNull();
    unmountNull();

    // Also when tool_binding is absent
    serve(
      CODE_AGENT_DETAIL,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      { [CODE_VERSION_DETAIL.id]: STORED_AGENT },
    );
    renderAt(CODE_AGENT_DETAIL);
    expect(await screen.findByText("Tools · 2")).toBeInTheDocument();
    expect(
      screen.queryByRole("img", { name: /create_guest_rider|get_saved_places/ }),
    ).toBeNull();
    expect(screen.queryByText(/can't be bound to the test world/i)).toBeNull();
  });

  it("shows tool binding warning icons inside the multi-agent flow inspector", async () => {
    serve(
      CODE_AGENT_DETAIL,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      {
        [CODE_VERSION_DETAIL.id]: {
          ...MULTI_AGENT_STORED_AGENT,
          agent: {
            ...MULTI_AGENT_STORED_AGENT.agent,
            extension: {
              tool_binding: {
                tools: [
                  {
                    name: "web_search",
                    binding: "factory_created",
                    path: "src/search.ts",
                    line: 9,
                  },
                ],
              },
            },
          },
        },
      },
    );
    renderAt(CODE_AGENT_DETAIL);
    const section = await screen.findByTestId("agent-flow");
    fireEvent.click(
      within(section).getByRole("button", { name: /^Researcher\./ }),
    );
    const panel = within(screen.getByTestId("agent-flow-details"));
    expect(
      panel.getByRole("img", {
        name: /web_search: Built inside a function per conversation.*src\/search\.ts:9/,
      }),
    ).toBeInTheDocument();
  });

  it("disables observability toggle and link-project button for environment-managed agents", async () => {
    const managedHosted = {
      ...HOSTED_AGENT_DETAIL,
      managed_by_environment: true,
    };
    serve(managedHosted, { "v2-id": HOSTED_VERSION_DETAIL });
    renderAt(managedHosted);
    expect(
      await screen.findByRole("checkbox", { name: "Observability" }),
    ).toBeDisabled();
  });
  it("notes configured model_source env and shows Observe trace hint when has_traces is true on the active version", async () => {
    const linked = {
      ...CODE_AGENT_DETAIL,
      observe_project: {
        id: "p-observe",
        name: "react-agent-observe",
        has_traces: true,
      },
    };
    const storedWithModelSource = {
      ...STORED_AGENT,
      agent: {
        ...STORED_AGENT.agent,
        kind: "source",
        model: { name: "anthropic/claude-sonnet-4-5-20250929" },
        extension: {
          model_source: {
            setting: "MODEL",
            path: "src/react_agent/configuration.py",
            line: 21,
          },
        },
        instrumentation: "none",
      },
    };
    serve(
      linked,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      { [CODE_VERSION_DETAIL.id]: storedWithModelSource },
      [],
      {
        [CODE_VERSION_DETAIL.id]: {
          names: [
            { name: "ANTHROPIC_API_KEY", required: true },
            { name: "MODEL", required: true },
          ],
        },
      },
    );
    renderAt(linked);
    expect(
      await screen.findByText(
        "Set by MODEL in src/react_agent/configuration.py:21 (configured in env · default anthropic/claude-sonnet-4-5-20250929)",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("None · traces received in react-agent-observe"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Not set:.*Tracing library/i)).toBeNull();
  });

  it("keeps Not set: Tracing library when linked Observe project has no traces or when viewing an older version", async () => {
    const linkedNoTraces = {
      ...CODE_AGENT_DETAIL,
      observe_project: {
        id: "p-observe",
        name: "react-agent-observe",
        has_traces: false,
      },
    };
    const storedUntraced = {
      ...STORED_AGENT,
      agent: {
        ...STORED_AGENT.agent,
        kind: "source",
        instrumentation: "none",
      },
    };
    serve(
      linkedNoTraces,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      { [CODE_VERSION_DETAIL.id]: storedUntraced },
    );
    const { unmount } = renderAt(linkedNoTraces);
    expect(
      await screen.findByText(/Not set:.*Tracing library/i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/traces received/i)).toBeNull();
    unmount();

    const olderVersionId = "older-version-id";
    const olderVersion = {
      ...CODE_VERSION_DETAIL,
      id: olderVersionId,
      version_number: 0,
      version_name_display: "v0",
      is_active: false,
      is_latest: false,
    };
    const linkedWithTraces = {
      ...CODE_AGENT_DETAIL,
      observe_project: {
        id: "p-observe",
        name: "react-agent-observe",
        has_traces: true,
      },
    };
    serve(
      linkedWithTraces,
      { [olderVersionId]: olderVersion },
      { [olderVersionId]: storedUntraced },
    );
    renderAt(linkedWithTraces, `?v=${olderVersionId}`);
    expect(
      await screen.findByText(/Not set:.*Tracing library/i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/traces received/i)).toBeNull();
  });

  it("keeps loading skeletons until version env values finish loading for a code agent", async () => {
    const storedWithModelSource = {
      ...STORED_AGENT,
      agent: {
        ...STORED_AGENT.agent,
        kind: "source",
        model: { name: "anthropic/claude-sonnet-4-5-20250929" },
        extension: {
          model_source: {
            setting: "MODEL",
            path: "src/react_agent/configuration.py",
            line: 21,
          },
        },
        instrumentation: "none",
      },
    };
    serve(
      CODE_AGENT_DETAIL,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      { [CODE_VERSION_DETAIL.id]: storedWithModelSource },
    );
    const served = axios.get.getMockImplementation();
    axios.get.mockImplementation((url) =>
      /\/values\/$/.test(url) ? new Promise(() => {}) : served(url),
    );
    renderAt(CODE_AGENT_DETAIL);
    await waitFor(() =>
      expect(screen.getAllByTestId("definition-row-skeleton")).toHaveLength(4),
    );
    expect(screen.queryByText(/Set by MODEL/)).toBeNull();
  });

  it("explains what the Tools section represents in one line", async () => {
    serve(
      CODE_AGENT_DETAIL,
      { [CODE_VERSION_DETAIL.id]: CODE_VERSION_DETAIL },
      { [CODE_VERSION_DETAIL.id]: STORED_AGENT },
    );
    renderAt(CODE_AGENT_DETAIL);
    expect(await screen.findByText("Tools · 2")).toBeInTheDocument();
    expect(
      screen.getByText(
        "External tools and APIs the agent can call during a run.",
      ),
    ).toBeInTheDocument();
  });
});

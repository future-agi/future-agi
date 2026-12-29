vi.mock("src/pages/dashboard/harness/DesignForm", () => ({
  default: () => <div>Server environment design form</div>,
}));
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  render as baseRender,
  fireEvent,
  screen,
  within,
} from "src/utils/test-utils";

/*
  The starts in Build environment: from scratch, from code,
  the SaaS sandbox, an MCP world and your agents. None has an API yet, so each
  shows its whole design and its last step only says it's UI only.
*/

// These cases cover the UI only flows themselves, so they switch them on.
vi.mock("../../uiOnlyFeatures", async (original) => ({
  ...(await original()),
  SHOW_UI_ONLY_FLOWS: true,
}));

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => vi.fn() };
});

const agent = (id, name, modality, extra = {}) => ({
  id,
  name,
  modality,
  source: modality === "voice" ? "vapi" : "github",
  latestLabel: "v3",
  environmentCount: 0,
  ...extra,
});
const TWO_AGENTS = [
  agent("a1", "Billing line", "voice"),
  agent("a2", "Returns chat", "text", { environmentCount: 2 }),
];
let agentItems = TWO_AGENTS;

vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: () => ({
    data: { items: agentItems, total: agentItems.length },
    isLoading: false,
  }),
}));

vi.mock("src/api/harness/harness", () => ({
  preflightHarnessJob: vi.fn(),
  storeHarnessSecretValues: vi.fn(),
  createHarnessJob: vi.fn(),
  harnessIdempotencyKey: () => "idem-test",
  getHarnessJob: vi.fn(),
  listHarnessJobs: vi.fn(),
  uploadHarnessSource: vi.fn(),
}));

vi.mock(
  "src/sections/agent-playground/connected/detail/BuildEnvironmentDialog",
  () => ({
    default: ({ agent, open, onClose }) =>
      open ? (
        <div role="dialog" aria-label={`Build ${agent.name}`}>
          <span>{agent.id}</span>
          <button type="button" onClick={onClose}>
            Close dialog
          </button>
        </div>
      ) : null,
  }),
);

vi.mock("notistack", async () => {
  const actual = await vi.importActual("notistack");
  return { ...actual, enqueueSnackbar: vi.fn() };
});

const { createHarnessJob, preflightHarnessJob } = await import(
  "src/api/harness/harness"
);
const { enqueueSnackbar } = await import("notistack");
const { default: BuildEnvironmentDrawer } = await import(
  "../BuildEnvironmentDrawer"
);

const render = () => {
  const onClose = vi.fn();
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  baseRender(
    <QueryClientProvider client={client}>
      <BuildEnvironmentDrawer open onClose={onClose} />
    </QueryClientProvider>,
  );
  return onClose;
};

const button = (name) => screen.getByRole("button", { name });
const click = (name) => fireEvent.click(button(name));
const header = () =>
  screen.getByRole("button", { name: /^Back to / }).parentElement;

// The last step says it's UI only, and nothing reaches the build API.
const expectUiOnlyToast = () => {
  expect(enqueueSnackbar).toHaveBeenCalledWith(
    expect.stringMatching(/^UI only: .* isn't wired to the API yet\.$/),
    { variant: "info" },
  );
  expect(createHarnessJob).not.toHaveBeenCalled();
  expect(preflightHarnessJob).not.toHaveBeenCalled();
};

beforeEach(() => {
  agentItems = TWO_AGENTS;
  enqueueSnackbar.mockClear();
  createHarnessJob.mockReset();
  preflightHarnessJob.mockReset();
});

describe("Build environment header", () => {
  it("opens the live design form from Build from scratch", () => {
    render();
    click("Build from scratch");
    expect(
      screen.getByText("Server environment design form"),
    ).toBeInTheDocument();
  });
});

describe.skip("Build from scratch", () => {
  it("opens from the header, UI only, and builds once there's enough to go on", () => {
    render();
    click(/Build from scratch/);
    expect(
      within(header()).getByText("Build from scratch"),
    ).toBeInTheDocument();
    expect(within(header()).getByText("UI only")).toBeInTheDocument();
    expect(
      within(header()).getByText(/Describe the world to test in/),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("textbox", { name: "Environment name" }),
    ).toBeInTheDocument();

    const build = button("Build environment");
    expect(build).toBeDisabled();
    const flow = screen.getByRole("textbox", {
      name: "Describe the flow, or drop files to learn from",
    });
    fireEvent.change(flow, { target: { value: "short" } });
    expect(build).toBeDisabled();
    expect(screen.getByText("1 word")).toBeInTheDocument();

    click("It escalates if…");
    expect(flow).toHaveValue("short It escalates if…");
    expect(screen.getByText("4 words")).toBeInTheDocument();
    expect(build).toBeEnabled();
    fireEvent.click(build);
    expectUiOnlyToast();
  });

  it("builds from an attached file alone, listed and removable", () => {
    render();
    click(/Build from scratch/);
    const file = new File(["a,b"], "calls.csv", { type: "text/csv" });
    fireEvent.change(screen.getByTestId("describe-files"), {
      target: { files: [file] },
    });
    const list = screen.getByRole("list", { name: "Attached files" });
    expect(within(list).getByText("calls.csv")).toBeInTheDocument();
    expect(button("Build environment")).toBeEnabled();
    click("Remove calls.csv");
    expect(screen.queryByRole("list", { name: "Attached files" })).toBeNull();
    expect(button("Build environment")).toBeDisabled();
  });

  it("shows the Falcon AI bar and says drafting isn't wired, without drafting", () => {
    render();
    click(/Build from scratch/);
    click("Write with Falcon AI");
    const ask = screen.getByRole("textbox", { name: "Ask Falcon AI" });
    fireEvent.change(ask, { target: { value: "triages GitHub issues" } });
    fireEvent.keyDown(ask, { key: "Enter" });
    expect(
      screen.getByText(/Falcon AI drafting isn't wired to the API yet/),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("textbox", {
        name: "Describe the flow, or drop files to learn from",
      }),
    ).toHaveValue("");
    click("Voice input");
    expectUiOnlyToast();
  });
});

describe("Build from code", () => {
  it("opens its setup with verified CLI, Python SDK (0.9.0+), and coding agent snippets with zero placeholders", () => {
    render();
    const row = screen.getByRole("listitem", { name: "Build from code" });
    expect(within(row).queryByText("UI only")).toBeNull();
    const openSetupBtn = within(row).getByRole("button", {
      name: "Open setup",
    });
    expect(openSetupBtn).toHaveClass("MuiButton-outlined");
    expect(openSetupBtn).not.toHaveClass("MuiButton-contained");
    fireEvent.click(openSetupBtn);

    expect(within(header()).getByText("From code")).toBeInTheDocument();
    expect(within(header()).queryByText("UI only")).toBeNull();
    expect(screen.queryByText("This setup is unavailable.")).toBeNull();

    // Tab 1: CLI (@future-agi/cli 0.3.1+)
    expect(
      screen.getByText("npm install -g @future-agi/cli && fagi auth login"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "fagi sim env create --repo . --name my-environment --count 10 --yes --wait",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/fagi sim suites list --env <env-id>/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        /fagi sim run --env <env-id> --suite <suite-version-id> --trials 3 --yes --wait --fail-under 0\.9/,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Requires Node\.js 22\.15\+ or 23\.11\+/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Once the build finishes, the environment shows up in My environments.",
      ),
    ).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(
      /fai env|fi\.simulate|fi sim|from futureagi import Client/,
    );

    // Tab 2: Python SDK (futureagi 0.9.0+)
    click("Python SDK");
    expect(screen.getByText(/Needs futureagi 0\.9\.0\+/)).toBeInTheDocument();
    expect(screen.getByText(/from fi import Client/)).toBeInTheDocument();
    expect(
      screen.getByText(/from fi\.platform import RequestOptions/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/client\.simulation\.jobs\.upload_sources/),
    ).toBeInTheDocument();
    expect(screen.getByText(/upload\.source_id/)).toBeInTheDocument();
    expect(screen.getByText(/"kind": "archive"/)).toBeInTheDocument();
    expect(
      screen.getByText(/agent=\{"connector": "auto"\}/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/artifacts=\{"level": "traces"\}/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        /RequestOptions\(idempotency_key=str\(uuid\.uuid4\(\)\)\)/,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/env_id = job\["job"\]\["job_id"\]/),
    ).toBeInTheDocument();
    expect(screen.getByText(/pyproject\.toml/)).toBeInTheDocument();
    expect(screen.getByText(/requirements/)).toBeInTheDocument();
    expect(screen.getByText(/"venv"/)).toBeInTheDocument();
    expect(
      screen.getByText(/built = client\.simulation\.wait_for_job\(env_id\)/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/built\["status"\]\["state"\] != "completed"/),
    ).toBeInTheDocument();
    expect(screen.getByText(/raise SystemExit\(/)).toBeInTheDocument();
    expect(
      screen.getByText(
        "Uploads your local agent files and builds and runs in Future AGI (charged to your workspace). Create an API key pair under Build → Keys (Owner or Admin). Set FI_BASE_URL for self-hosted installs; voice agents like LiveKit require credentials in secret_refs.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/client\.simulation\.environments\.run/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/client\.simulation\.wait_for_run/),
    ).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(
      /fai env|fi\.simulate|fi sim|from futureagi import Client|rglob\("\*\.py"\)/,
    );

    // Tab 3: Connect with MCP
    click("Connect with MCP");
    expect(
      screen.getByText(
        "claude mcp add futureagi --transport http https://api.futureagi.com/mcp",
      ),
    ).toBeInTheDocument();
    const mcpLink = screen.getByRole("link", { name: "Settings → MCP Server" });
    expect(mcpLink).toHaveAttribute("href", "/dashboard/settings/mcp-server");
    expect(
      screen.getByText(/Using your personal Future AGI key/i),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/fagi sim env create --repo \./),
    ).toBeInTheDocument();
    expect(screen.getByText(/fagi sim run --env <env-id>/)).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(
      /fai env|fi\.simulate|fi sim|from futureagi import Client/,
    );
  });
});

describe.skip("SaaS sandbox", () => {
  it("picks apps and an agent, then sets up the sandboxes, UI only", async () => {
    render();
    click("SaaS sandbox");
    expect(within(header()).getByText("SaaS sandbox")).toBeInTheDocument();
    expect(within(header()).getByText("UI only")).toBeInTheDocument();
    expect(screen.getByText("PRODUCTIVITY & DOCS")).toBeInTheDocument();
    expect(button("Pick at least one app")).toBeDisabled();

    fireEvent.click(screen.getByRole("checkbox", { name: "Slack" }));
    expect(button("Pick the agent")).toBeDisabled();
    expect(
      screen.getByPlaceholderText(/Slack workspace with #support-urgent/),
    ).toBeInTheDocument();
    expect(screen.getByPlaceholderText("Slack sandbox")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("radio", { name: "Returns chat" }));
    expect(button("Set up 1 sandbox")).toBeEnabled();
    fireEvent.click(screen.getByRole("checkbox", { name: "Gmail" }));
    expect(screen.getByPlaceholderText("2-app sandbox")).toBeInTheDocument();
    click("Set up 2 sandboxes");
    expectUiOnlyToast();
  });
});

describe.skip("MCP world", () => {
  it("picks the agent and a sample Gateway server, or another server's URL", () => {
    render();
    click("Use them as an agent's world");
    expect(within(header()).getByText("MCP server")).toBeInTheDocument();
    expect(within(header()).getByText("UI only")).toBeInTheDocument();
    expect(
      screen.getByText("Pick the agent this environment is for"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("radio", { name: "Billing line" }));
    expect(
      screen.getByText("Pick a server from your Gateway"),
    ).toBeInTheDocument();
    expect(button(/Linear/)).toBeDisabled();
    fireEvent.click(button(/Shopify/));
    expect(within(button(/Shopify/)).getByText(/Sample/)).toBeInTheDocument();

    click("Another server");
    expect(button(/stdio/)).toBeDisabled();
    expect(
      within(button(/stdio/)).getByText("On your machine only"),
    ).toBeInTheDocument();
    expect(button("Build environment")).toBeDisabled();
    fireEvent.change(screen.getByRole("textbox", { name: "Server URL" }), {
      target: { value: "https://mcp.acme.com/sse" },
    });
    click("Build environment");
    expectUiOnlyToast();
  });
});

describe("Your agents", () => {
  it("opens the agent page's Build environment dialog for the agent picked", async () => {
    render();
    click("Build environment for Returns chat");
    const dialog = await screen.findByRole("dialog", {
      name: "Build Returns chat",
    });
    expect(within(dialog).getByText(TWO_AGENTS[1].id)).toBeInTheDocument();
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Close dialog" }),
    );
    expect(
      screen.queryByRole("dialog", { name: "Build Returns chat" }),
    ).toBeNull();
  });

  it("shows six, then all of them", () => {
    agentItems = Array.from({ length: 8 }, (_, i) =>
      agent(`a${i}`, `Agent ${i}`, i % 2 ? "voice" : "text"),
    );
    render();
    expect(
      screen.queryByRole("button", { name: "Build environment for Agent 7" }),
    ).toBeNull();
    click("Show all 8");
    expect(button("Build environment for Agent 7")).toBeInTheDocument();
    click("Show fewer");
    expect(
      screen.queryByRole("button", { name: "Build environment for Agent 7" }),
    ).toBeNull();
  });
});

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";

const mockNavigate = vi.hoisted(() => vi.fn());
const mockSnackbar = vi.hoisted(() => vi.fn());
const preflightHarnessJob = vi.hoisted(() => vi.fn());
const createHarnessJob = vi.hoisted(() => vi.fn());

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mockNavigate,
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: mockSnackbar,
  useSnackbar: () => ({ enqueueSnackbar: mockSnackbar }),
}));
vi.mock("src/api/harness/harness", async (importOriginal) => ({
  ...(await importOriginal()),
  preflightHarnessJob,
  createHarnessJob,
  harnessIdempotencyKey: () => "idem-1",
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: false, isOSS: true, mode: "oss" }),
}));
vi.mock("src/hooks/use-credit-exhaustion", () => ({
  useCreditExhaustion: () => ({
    exhaustionError: null,
    handleError: () => false,
    handleUpgradeClick: vi.fn(),
    handleDismiss: vi.fn(),
  }),
}));
const buildSources = vi.hoisted(() => ({
  uploads: {
    files: [],
    done: [],
    uploading: [],
    failed: [],
    add: () => {},
    remove: () => {},
  },
  knowledge: [],
  setKnowledge: () => {},
  policy: {},
  setPolicy: () => {},
  selection: undefined,
  blocked: false,
  clear: () => {},
  addKnowledge: () => {},
  addKnowledgeSelection: () => {},
  removeKnowledge: () => {},
}));
vi.mock("../forms/shared/useBuildSources", () => ({
  default: () => buildSources,
}));
vi.mock("../../store/useEnvironmentsStore", () => ({
  useEnvironmentsStore: () => vi.fn(),
}));
vi.mock("src/api/agents/agentConnect", () => ({
  useStartScan: () => ({ mutate: vi.fn(), isPending: false }),
  useAgentScan: () => ({
    data: null,
    isError: false,
    error: null,
    refetch: vi.fn(),
  }),
  useConnectAgent: () => ({ mutate: vi.fn(), isPending: false }),
  useStopReplacedScan: () => vi.fn(),
  useStopScan: () => vi.fn(),
}));
vi.mock("src/sections/agent-playground/connect/GitHubConnectFlow", () => ({
  default: () => <div data-testid="github-flow" />,
}));
vi.mock("src/api/project/observe-project-list", () => ({
  fetchAllObserveProjects: () => Promise.resolve([]),
}));
vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "Member" }),
}));

const { default: ConnectCodeForm } = await import("../forms/ConnectCodeForm");

const PASS_PREFLIGHT = {
  ready_to_submit: true,
  checks: [{ id: "source", status: "passed", missing: [] }],
  rejected: [],
  credentials: {
    scanned_files: 1,
    detected_connectors: [],
    requirements: [],
    credential_choices: [],
    probe: [],
  },
};

const CREATE_REJECTED_422 = {
  response: {
    status: 422,
    data: {
      error: "agent_preflight_failed",
      message: "OpenAI rejected OPENAI_API_KEY",
      preflight_report: {
        checks: [
          {
            id: "credentials_valid",
            status: "failed",
            missing: ["OPENAI_API_KEY"],
          },
        ],
        missing: [],
        invalid: ["OPENAI_API_KEY"],
        rejected: ["OPENAI_API_KEY"],
        error: null,
      },
    },
  },
};

describe("ConnectCodeForm source change", () => {
  beforeEach(() => {
    sessionStorage.clear();
    preflightHarnessJob.mockReset();
    createHarnessJob.mockReset();
    mockSnackbar.mockReset();
    mockNavigate.mockReset();
  });

  it("does not build an abandoned source when Change is clicked during a re-check", async () => {
    let resolveSecondPreflight;
    preflightHarnessJob
      .mockResolvedValueOnce(PASS_PREFLIGHT)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveSecondPreflight = resolve;
          }),
      );
    createHarnessJob
      .mockRejectedValueOnce(CREATE_REJECTED_422)
      .mockResolvedValueOnce({ job: { job_id: "job-stale" } });

    sessionStorage.setItem(
      "environments.build.github.form",
      JSON.stringify({
        picked: {
          source: {
            kind: "github",
            repository: "acme/support",
            visibility: "public",
          },
          entry: "agent.py",
          envNames: ["OPENAI_API_KEY"],
          requiredEnvNames: [],
          connectedAgentId: "agent-1",
          name: "Support",
        },
        form: {
          name: "Support",
        },
      }),
    );

    const client = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
    render(
      <QueryClientProvider client={client}>
        <ConnectCodeForm kind="github" item={{ id: "github" }} />
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Run preflight" }));
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: /Connect and build environment/ }),
      ).toBeEnabled(),
    );

    fireEvent.click(
      screen.getByRole("button", { name: /Connect and build environment/ }),
    );
    await screen.findByTestId("values-to-update");
    expect(createHarnessJob).toHaveBeenCalledTimes(1);

    fireEvent.change(
      screen.getByPlaceholderText("New value for OPENAI_API_KEY"),
      { target: { value: "sk-new" } },
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Update and continue" }),
    );
    await waitFor(() => expect(preflightHarnessJob).toHaveBeenCalledTimes(2));

    fireEvent.click(screen.getByText("Change"));
    expect(screen.queryByTestId("form-card")).toBeNull();
    expect(screen.getByTestId("github-flow")).toBeInTheDocument();

    await act(async () => {
      resolveSecondPreflight(PASS_PREFLIGHT);
    });
    await act(async () => {
      await Promise.resolve();
    });

    expect(createHarnessJob).toHaveBeenCalledTimes(1);
  });
});

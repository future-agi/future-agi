import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";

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
vi.mock("src/api/project/observe-project-list", () => ({
  fetchAllObserveProjects: () => Promise.resolve([]),
}));
vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "Member" }),
}));

const { default: ConnectCodeForm } = await import("../forms/ConnectCodeForm");

const FILE = "GOOGLE_APPLICATION_CREDENTIALS_JSON";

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

const CREATE_REFUSED_422 = {
  response: {
    status: 422,
    data: {
      error: "agent_preflight_failed",
      message: "The agent's values didn't pass their check",
      preflight_report: {
        checks: [
          {
            id: "credentials_valid",
            status: "failed",
            missing: ["OPENAI_API_KEY"],
          },
          { id: "credential_files", status: "failed", missing: [FILE] },
        ],
        missing: ["SEARCH_TOKEN", FILE],
        invalid: ["OPENAI_API_KEY"],
        rejected: ["OPENAI_API_KEY"],
        error: null,
      },
    },
  },
};

const UPLOAD_PICKED = {
  source: { kind: "archive", archive_artifact_id: "src-1" },
  folderName: "support-agent",
  entry: "agent.py",
  envNames: ["OPENAI_API_KEY"],
  requiredEnvNames: ["OPENAI_API_KEY"],
  name: "Support",
};

const CONNECTED_PICKED = {
  source: { kind: "github", repository: "acme/support", visibility: "public" },
  entry: "agent.py",
  envNames: ["OPENAI_API_KEY"],
  requiredEnvNames: ["OPENAI_API_KEY"],
  connectedAgentId: "agent-1",
  name: "Support",
};

const renderForm = (kind, picked) => {
  sessionStorage.setItem(
    `environments.build.${kind}.form`,
    JSON.stringify({ picked, form: { name: "Support" } }),
  );
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  render(
    <QueryClientProvider client={client}>
      <ConnectCodeForm kind={kind} item={{ id: kind }} />
    </QueryClientProvider>,
  );
};

const buildButton = () =>
  screen.getByRole("button", { name: /Connect and build environment/ });

const preflightThenBuild = async () => {
  fireEvent.click(screen.getByRole("button", { name: "Run preflight" }));
  await waitFor(() => expect(buildButton()).toBeEnabled());
  fireEvent.click(buildButton());
  await waitFor(() => expect(createHarnessJob).toHaveBeenCalledTimes(1));
};

const footer = () => within(screen.getByTestId("form-footer"));

describe("ConnectCodeForm values to fix", () => {
  beforeEach(() => {
    sessionStorage.clear();
    preflightHarnessJob.mockReset();
    createHarnessJob.mockReset();
    mockSnackbar.mockReset();
    mockNavigate.mockReset();
    preflightHarnessJob.mockResolvedValue(PASS_PREFLIGHT);
  });

  it("marks the refused values on the fields already shown, with no second form", async () => {
    createHarnessJob.mockRejectedValueOnce(CREATE_REFUSED_422);
    renderForm("upload", UPLOAD_PICKED);

    await preflightThenBuild();

    expect(
      await screen.findByTestId("env-error-OPENAI_API_KEY"),
    ).toHaveTextContent("The provider rejected this value. Paste a new one.");
    expect(screen.getByTestId("env-error-SEARCH_TOKEN")).toHaveTextContent(
      "Missing required value. Add it before continuing.",
    );
    expect(screen.getByTestId("credential-file-error")).toHaveTextContent(
      "Missing required credential file",
    );
    expect(screen.queryByTestId(`env-row-${FILE}`)).toBeNull();
    expect(screen.queryByTestId("values-to-update")).toBeNull();
    expect(
      footer().getByText(
        "Update the highlighted values above, then run preflight again",
      ),
    ).toBeInTheDocument();
    expect(buildButton()).toBeDisabled();
  });

  it("drops the highlight once the refused value is edited", async () => {
    createHarnessJob.mockRejectedValueOnce(CREATE_REFUSED_422);
    renderForm("upload", UPLOAD_PICKED);
    await preflightThenBuild();
    await screen.findByTestId("env-error-OPENAI_API_KEY");

    fireEvent.change(screen.getByTestId("env-value-OPENAI_API_KEY"), {
      target: { value: "sk-new" },
    });

    expect(screen.queryByTestId("env-error-OPENAI_API_KEY")).toBeNull();
    expect(
      footer().queryByText(
        "Update the highlighted values above, then run preflight again",
      ),
    ).toBeNull();
  });

  it("keeps the values form under preflight for a connected agent", async () => {
    createHarnessJob.mockRejectedValueOnce(CREATE_REFUSED_422);
    renderForm("github", CONNECTED_PICKED);

    await preflightThenBuild();

    expect(await screen.findByTestId("values-to-update")).toBeInTheDocument();
    expect(screen.getByTestId("connected-agent-keys")).toBeInTheDocument();
    expect(screen.queryByTestId("env-error-OPENAI_API_KEY")).toBeNull();
    expect(
      footer().getByText("Update the values above to continue"),
    ).toBeInTheDocument();
  });

  it("sends the names the form marks required with the build", async () => {
    createHarnessJob.mockResolvedValueOnce({ job: { job_id: "job-1" } });
    renderForm("upload", UPLOAD_PICKED);

    await preflightThenBuild();

    expect(createHarnessJob.mock.calls[0][0].required_env_names).toEqual([
      "OPENAI_API_KEY",
    ]);
  });

  it("sends no required names for a connected agent", async () => {
    createHarnessJob.mockResolvedValueOnce({ job: { job_id: "job-1" } });
    renderForm("github", CONNECTED_PICKED);

    await preflightThenBuild();

    expect(createHarnessJob.mock.calls[0][0]).not.toHaveProperty(
      "required_env_names",
    );
  });
});

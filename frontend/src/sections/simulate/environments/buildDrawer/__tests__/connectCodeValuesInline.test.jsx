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

  it("marks the scan's one-of group and sends it with the build", async () => {
    createHarnessJob.mockResolvedValueOnce({ job: { job_id: "job-1" } });
    renderForm("upload", {
      ...UPLOAD_PICKED,
      requiredEnvNames: [],
      requiredEnvChoices: [["AGENTCC_API_KEY", "OPENAI_API_KEY"]],
    });

    expect(screen.getByTestId("env-choice-AGENTCC_API_KEY")).toHaveTextContent(
      "One of AGENTCC_API_KEY or OPENAI_API_KEY is needed.",
    );
    expect(screen.getByTestId("env-required-count")).toHaveTextContent(
      "0 of 1 required set",
    );
    fireEvent.change(screen.getByTestId("env-value-AGENTCC_API_KEY"), {
      target: { value: "cc-1" },
    });
    expect(screen.getByTestId("env-required-count")).toHaveTextContent(
      "1 of 1 required set",
    );

    await preflightThenBuild();

    const body = createHarnessJob.mock.calls[0][0];
    expect(body.required_env_choices).toEqual([
      ["AGENTCC_API_KEY", "OPENAI_API_KEY"],
    ]);
    expect(body.credential_values).toMatchObject({ AGENTCC_API_KEY: "cc-1" });
    expect(body).not.toHaveProperty("required_env_names");
  });

  it("sends no groups for a connected agent", async () => {
    createHarnessJob.mockResolvedValueOnce({ job: { job_id: "job-1" } });
    renderForm("github", {
      ...CONNECTED_PICKED,
      requiredEnvChoices: [["AGENTCC_API_KEY", "OPENAI_API_KEY"]],
    });

    await preflightThenBuild();

    expect(createHarnessJob.mock.calls[0][0]).not.toHaveProperty(
      "required_env_choices",
    );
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

describe("ConnectCodeForm entry file", () => {
  const OFFERED = {
    ...UPLOAD_PICKED,
    entry: "src/main.ts",
    entryOptions: [
      { path: "src/main.ts", reason: "picked" },
      { path: "src/server.ts", reason: "start_command" },
    ],
  };
  const entryInput = () =>
    within(screen.getByTestId("entry-picker")).getByRole("combobox");

  beforeEach(() => {
    sessionStorage.clear();
    preflightHarnessJob.mockReset();
    createHarnessJob.mockReset();
    preflightHarnessJob.mockResolvedValue(PASS_PREFLIGHT);
  });

  it("shows the folder with its entry and lists the entries the scan offered", () => {
    renderForm("upload", OFFERED);

    expect(screen.getByTestId("form-source-line")).toHaveTextContent(
      "support-agent · src/main.ts · Change",
    );
    fireEvent.mouseDown(entryInput());
    expect(
      screen.getByRole("option", { name: /src\/server\.ts/ }),
    ).toHaveTextContent("Dockerfile start command");
  });

  it("builds from the entry picked", async () => {
    createHarnessJob.mockResolvedValueOnce({ job: { job_id: "job-1" } });
    renderForm("upload", OFFERED);
    fireEvent.mouseDown(entryInput());
    fireEvent.click(screen.getByRole("option", { name: /src\/server\.ts/ }));

    await preflightThenBuild();

    expect(preflightHarnessJob.mock.calls[0][0].metadata.agent_entry).toBe(
      "src/server.ts",
    );
    expect(createHarnessJob.mock.calls[0][0].metadata.agent_entry).toBe(
      "src/server.ts",
    );
  });

  it("builds from a typed entry file", async () => {
    createHarnessJob.mockResolvedValueOnce({ job: { job_id: "job-1" } });
    renderForm("upload", OFFERED);
    fireEvent.change(entryInput(), { target: { value: "bin/run.ts" } });

    await preflightThenBuild();

    expect(createHarnessJob.mock.calls[0][0].metadata.agent_entry).toBe(
      "bin/run.ts",
    );
  });

  it("keeps preflight off for a typed path that is not a relative file path", () => {
    renderForm("upload", OFFERED);
    fireEvent.change(entryInput(), { target: { value: "../server.ts" } });

    expect(entryInput()).toHaveAttribute("aria-invalid", "true");
    expect(
      screen.getByRole("button", { name: "Run preflight" }),
    ).toBeDisabled();
  });

  it("builds a new agent, not the connected one, once another entry is picked", () => {
    renderForm("github", {
      ...CONNECTED_PICKED,
      entryOptions: [
        { path: "agent.py", reason: "picked" },
        { path: "server.py", reason: "serves" },
      ],
    });
    expect(screen.getByTestId("connected-agent-keys")).toBeInTheDocument();

    fireEvent.mouseDown(entryInput());
    fireEvent.click(screen.getByRole("option", { name: /server\.py/ }));

    expect(screen.queryByTestId("connected-agent-keys")).toBeNull();
    expect(screen.getByTestId("form-source-line")).toHaveTextContent(
      "acme/support · server.py · Change",
    );
  });
});

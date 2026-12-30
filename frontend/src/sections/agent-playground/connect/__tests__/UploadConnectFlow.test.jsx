import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { keyGate } from "src/sections/common/agents/keyGate";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import UploadConnectFlow from "../UploadConnectFlow";

const mockConnect = vi.fn();
const mockUpload = vi.fn();
const mockUploadSecretFile = vi.fn();
const mockStopScan = vi.fn();
const startScanState = vi.hoisted(() => ({
  mutate: () => {},
  isPending: false,
}));
const scanState = vi.hoisted(() => ({
  data: null,
  isError: false,
  error: null,
  refetch: () => {},
}));

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => vi.fn() };
});

vi.mock("src/api/agents/agentConnect", () => ({
  useStartScan: () => ({ ...startScanState }),
  useAgentScan: () => ({ ...scanState }),
  useConnectAgent: () => ({ mutate: mockConnect, isPending: false }),
  useStopReplacedScan: () => mockStopScan,
  useStopScan: () => mockStopScan,
}));

vi.mock("src/api/simulate-environments/environments", () => ({
  useUploadSecretFile: () => ({
    mutate: mockUploadSecretFile,
    isPending: false,
    error: null,
  }),
}));

vi.mock("src/pages/dashboard/harness/sourceUpload", () => ({
  prepareSourceFolder: (files) => ({
    name: files[0].name,
    files,
    totalBytes: 10,
  }),
  prepareSourceZip: (file) => ({
    archive: file,
    name: file.name,
    totalBytes: 10,
  }),
  uploadSourceFolder: (...args) => mockUpload(...args),
  uploadErrorText: () => "The upload failed",
}));

const checkState = vi.hoisted(() => ({
  ready: true,
  keys: null,
  status: "idle",
  result: undefined,
  error: null,
  run: vi.fn(),
  reset: vi.fn(),
}));

vi.mock("../useConnectPreflight", () => ({ default: () => checkState }));

const resetClears = { on: false };

vi.mock("src/api/project/observe-project-list", () => ({
  fetchAllObserveProjects: () => Promise.resolve([]),
}));

vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "Member" }),
}));

const FOLDER = { name: "support-agent", sourceId: "src-1", files: 3 };

const renderUpload = (props = {}) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return renderWithRouter(
    <QueryClientProvider client={client}>
      <UploadConnectFlow {...props} />
    </QueryClientProvider>,
  );
};

const startAt = (scan, props = {}) => {
  scanState.data = scan;
  sessionStorage.setItem(
    "agents.connect.upload.draft",
    JSON.stringify({ stage: "pick", folder: FOLDER, scanId: "scan-1" }),
  );
  renderUpload(props);
};

const connectBody = () => {
  fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));
  fireEvent.click(screen.getByRole("button", { name: /^Connect agent/ }));
  return mockConnect.mock.calls[0][0];
};

const pickFolder = (name) =>
  fireEvent.change(document.querySelector('input[type="file"]'), {
    target: { files: [new File(["x"], name)] },
  });

const keyReport = (probe, checks = [], requirements = []) => ({
  ready_to_submit: false,
  checks: [{ id: "source", status: "passed" }, ...checks],
  credentials: { requirements, probe, credential_choices: [] },
});

const xKeyProbe = (flags) => ({
  provider: "openai",
  label: "OpenAI",
  aliases: ["X_KEY"],
  ok: false,
  ...flags,
});

const pick = (name) =>
  fireEvent.click(
    within(screen.getByTestId(`found-agent-${name}`)).getByRole("radio"),
  );

beforeEach(() => {
  vi.mocked(useSimulationAccess).mockReturnValue({
    canCreate: true,
    canEdit: true,
    canRun: true,
  });
  checkState.ready = true;
  checkState.keys = null;
  checkState.status = "idle";
  checkState.result = undefined;
  resetClears.on = false;
  checkState.reset = vi.fn(() => {
    if (resetClears.on) checkState.result = undefined;
  });
  sessionStorage.clear();
  mockConnect.mockReset();
  mockUpload.mockReset();
  mockUploadSecretFile.mockReset();
  mockStopScan.mockReset();
  startScanState.mutate = vi.fn();
  startScanState.isPending = false;
  scanState.data = null;
  scanState.isError = false;
  scanState.error = null;
  scanState.refetch = () => {};
});

describe("UploadConnectFlow", () => {
  it("never offers to name a folder inside the upload", () => {
    startAt({
      status: "completed",
      agents: [
        { name: "support", subfolder: "", entry: "agent.py", envNames: [] },
      ],
    });

    expect(screen.queryByText(/Name its folder/)).toBeNull();
    expect(
      screen.getByText("Connect the uploaded folder anyway"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("found-agent-support")).toHaveTextContent(
      "the whole folder · agent.py",
    );
    expect(screen.queryByText(/repository root/)).toBeNull();
  });

  it("sends one connect for two clicks until the first settles", () => {
    startAt({ status: "completed", agents: [] });
    fireEvent.click(screen.getByText("Connect the uploaded folder anyway"));
    fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));
    const button = screen.getByRole("button", { name: /^Connect agent/ });

    fireEvent.click(button);
    fireEvent.click(button);
    expect(mockConnect).toHaveBeenCalledTimes(1);

    act(() => mockConnect.mock.calls[0][1].onSettled());
    fireEvent.click(button);
    expect(mockConnect).toHaveBeenCalledTimes(2);
  });

  it("connects the whole upload when the agent isn't listed", () => {
    startAt({ status: "completed", agents: [] });

    fireEvent.click(screen.getByText("Connect the uploaded folder anyway"));
    expect(screen.getByTestId("connect-whole-upload")).toHaveTextContent(
      "support-agent",
    );

    expect(connectBody()).toEqual({
      kind: "archive",
      archive_artifact_id: "src-1",
      name: "support-agent",
      env_values: {},
      reserve_project: true,
    });
  });

  it("connects the whole upload after a failed scan", () => {
    startAt({ status: "failed", failure: { message: "No entry file" } });

    expect(screen.queryByText(/folder yourself/)).toBeNull();
    fireEvent.click(screen.getByText("Connect the uploaded folder anyway"));

    expect(connectBody()).not.toHaveProperty("subfolder");
  });

  it("sends no folder for an agent the scan found", () => {
    startAt({
      status: "completed",
      agents: [
        {
          name: "support",
          subfolder: "agents/support",
          entry: "a.py",
          envNames: [],
        },
      ],
    });

    fireEvent.click(screen.getByRole("radio"));

    expect(connectBody()).not.toHaveProperty("subfolder");
  });

  it("says the scan couldn't be checked and retries, instead of spinning", () => {
    scanState.isError = true;
    scanState.error = { message: "Network Error" };
    scanState.refetch = vi.fn();
    startAt(undefined);

    expect(screen.queryByText(/Reading the upload/)).toBeNull();
    expect(screen.getByText("Couldn't check on the scan")).toBeInTheDocument();
    expect(screen.getByText("Network Error")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(scanState.refetch).toHaveBeenCalledTimes(1);
  });

  it("connects the entry file of the agent picked", () => {
    startAt({
      status: "completed",
      agents: [
        { name: "support", subfolder: "", entry: "support.py", envNames: [] },
        { name: "billing", subfolder: "", entry: "billing.py", envNames: [] },
      ],
    });

    pick("billing");

    expect(connectBody()).toMatchObject({
      archive_artifact_id: "src-1",
      entry: "billing.py",
    });
  });

  it("sends only the values of the agent picked", () => {
    startAt({
      status: "completed",
      agents: [
        { name: "x", subfolder: "", entry: "x.py", envNames: ["X_KEY"] },
        { name: "y", subfolder: "", entry: "y.py", envNames: ["Y_KEY"] },
      ],
    });

    pick("x");
    fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));
    fireEvent.change(screen.getByTestId("env-value-X_KEY"), {
      target: { value: "secret-x" },
    });
    fireEvent.click(screen.getByRole("button", { name: /^Back/ }));
    pick("y");

    expect(connectBody().env_values).toEqual({});
  });

  it("holds the folder while the agents are being found", () => {
    startScanState.isPending = true;
    sessionStorage.setItem(
      "agents.connect.upload.draft",
      JSON.stringify({ stage: "source", folder: FOLDER }),
    );
    renderUpload();

    expect(screen.getByTestId("connect-upload-dropzone")).toBeDisabled();
  });

  it("reports a ZIP pick and says the ZIP is uploading", async () => {
    mockUpload.mockReturnValue(new Promise(() => {}));
    const onSourceKind = vi.fn();
    renderUpload({ onSourceKind });
    expect(onSourceKind).toHaveBeenLastCalledWith(null);

    fireEvent.change(
      document.querySelector('input[type="file"][accept*=".zip"]'),
      { target: { files: [new File(["PK"], "support-desk.zip")] } },
    );

    await waitFor(() => expect(onSourceKind).toHaveBeenLastCalledWith("zip"));
    expect(screen.getByText("Uploading the ZIP")).toBeInTheDocument();
  });

  it("keeps the drawer title until a source is picked and resets it when a ZIP upload fails", async () => {
    mockUpload.mockRejectedValueOnce(new Error("rejected"));
    const onSourceKind = vi.fn();
    renderUpload({ onSourceKind });
    expect(onSourceKind).not.toHaveBeenCalledWith("folder");

    fireEvent.change(
      document.querySelector('input[type="file"][accept*=".zip"]'),
      { target: { files: [new File(["PK"], "support-desk.zip")] } },
    );

    await waitFor(() => expect(onSourceKind).toHaveBeenCalledWith("zip"));
    await waitFor(() => expect(onSourceKind).toHaveBeenLastCalledWith(null));
  });

  it("reports the kind of an upload kept from before", () => {
    sessionStorage.setItem(
      "agents.connect.upload.draft",
      JSON.stringify({
        stage: "pick",
        folder: { ...FOLDER, kind: "zip", name: "support-agent.zip" },
      }),
    );
    const onSourceKind = vi.fn();
    renderUpload({ onSourceKind });

    expect(onSourceKind).toHaveBeenLastCalledWith("zip");
    expect(screen.getByText("support-agent.zip")).toBeInTheDocument();
  });

  it("forgets the first upload once another folder is picked", async () => {
    mockUpload
      .mockResolvedValueOnce({ source_id: "src-1" })
      .mockRejectedValueOnce(new Error("rejected"));
    renderUpload();

    pickFolder("first");
    await waitFor(() => expect(startScanState.mutate).toHaveBeenCalledTimes(1));
    pickFolder("second");
    expect(
      await screen.findByTestId("connect-upload-dropzone-error"),
    ).toHaveTextContent("The upload failed");

    expect(screen.getByRole("button", { name: /^Continue/ })).toBeDisabled();
    expect(startScanState.mutate).toHaveBeenCalledTimes(1);
  });

  it("stops a scan that comes back after the upload was replaced", async () => {
    mockUpload
      .mockResolvedValueOnce({ source_id: "src-1" })
      .mockRejectedValueOnce(new Error("rejected"));
    renderUpload();

    pickFolder("first");
    await waitFor(() => expect(startScanState.mutate).toHaveBeenCalledTimes(1));
    pickFolder("second");
    await screen.findByTestId("connect-upload-dropzone-error");
    scanState.data = {
      status: "completed",
      agents: [
        { name: "support", subfolder: "", entry: "agent.py", envNames: [] },
      ],
    };
    act(() =>
      startScanState.mutate.mock.calls[0][1].onSuccess({ id: "scan-old" }),
    );

    expect(mockStopScan).toHaveBeenCalledWith("scan-old");
    expect(screen.queryByTestId("found-agent-support")).toBeNull();
  });

  it("keeps the scan of the upload still shown", async () => {
    mockUpload.mockResolvedValueOnce({ source_id: "src-9" });
    renderUpload();

    pickFolder("support-agent");
    await waitFor(() => expect(startScanState.mutate).toHaveBeenCalledTimes(1));
    act(() =>
      startScanState.mutate.mock.calls[0][1].onSuccess({ id: "scan-9" }),
    );

    expect(mockStopScan).not.toHaveBeenCalled();
  });

  it("picks the only agent found and doesn't pick it again after the whole folder is chosen", async () => {
    mockUpload.mockResolvedValueOnce({ source_id: "src-9" });
    renderUpload();

    pickFolder("support-agent");
    await waitFor(() => expect(startScanState.mutate).toHaveBeenCalledTimes(1));
    scanState.data = {
      status: "completed",
      agents: [
        { name: "support", subfolder: "", entry: "agent.py", envNames: [] },
      ],
    };
    act(() =>
      startScanState.mutate.mock.calls[0][1].onSuccess({ id: "scan-9" }),
    );

    expect(screen.getByRole("radio", { name: "support" })).toBeChecked();
    fireEvent.click(screen.getByText("Connect the uploaded folder anyway"));
    fireEvent.click(screen.getByText("Back to the agents we found"));

    expect(screen.getByRole("radio", { name: "support" })).not.toBeChecked();
    expect(screen.getByRole("button", { name: /^Continue/ })).toBeDisabled();
  });

  const SUPPORT_AND_BILLING = {
    status: "completed",
    agents: [
      {
        name: "support",
        subfolder: "",
        entry: "support.py",
        envNames: ["SUPPORT_API_KEY", "SUPPORT_DB_URL"],
        requiredEnvNames: ["SUPPORT_API_KEY"],
      },
      {
        name: "billing",
        subfolder: "",
        entry: "billing.py",
        envNames: ["BILLING_API_KEY", "BILLING_DB_URL"],
        requiredEnvNames: ["BILLING_API_KEY"],
      },
    ],
  };

  const scanTwoAgents = async () => {
    mockUpload.mockResolvedValueOnce({ source_id: "src-9" });
    renderUpload();
    pickFolder("support-desk");
    await waitFor(() => expect(startScanState.mutate).toHaveBeenCalledTimes(1));
    scanState.data = SUPPORT_AND_BILLING;
    act(() =>
      startScanState.mutate.mock.calls[0][1].onSuccess({ id: "scan-9" }),
    );
  };

  it("lists both agents an upload holds, picks neither and keeps Continue off", async () => {
    await scanTwoAgents();

    expect(screen.getByTestId("found-agent-support")).toBeInTheDocument();
    expect(screen.getByTestId("found-agent-billing")).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "support" })).not.toBeChecked();
    expect(screen.getByRole("radio", { name: "billing" })).not.toBeChecked();
    expect(screen.getByRole("button", { name: /^Continue/ })).toBeDisabled();
    expect(screen.getByText("Pick the agent to connect")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Run preflight" })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Connect agent/ })).toBeNull();
  });

  it("preflights and connects the second of two agents once picked, with its own required keys", async () => {
    checkState.run.mockClear();
    await scanTwoAgents();

    pick("billing");
    expect(screen.getByRole("radio", { name: "support" })).not.toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));

    expect(
      within(screen.getByTestId("env-row-BILLING_API_KEY")).getByTestId(
        "required-mark",
      ),
    ).toHaveTextContent("*");
    expect(
      within(screen.getByTestId("env-row-BILLING_DB_URL")).queryByTestId(
        "required-mark",
      ),
    ).toBeNull();
    expect(screen.queryByTestId("env-row-SUPPORT_API_KEY")).toBeNull();
    expect(screen.queryByTestId("env-row-SUPPORT_DB_URL")).toBeNull();

    fireEvent.change(screen.getByTestId("env-value-BILLING_API_KEY"), {
      target: { value: "sk-billing" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Run preflight" }));
    expect(checkState.run).toHaveBeenCalledTimes(1);
    expect(checkState.run.mock.calls[0][0]).toMatchObject({
      kind: "upload",
      archive_artifact_id: "src-9",
      entry: "billing.py",
      envValues: { BILLING_API_KEY: "sk-billing" },
    });

    fireEvent.click(screen.getByRole("button", { name: /^Connect agent/ }));
    expect(mockConnect.mock.calls[0][0]).toMatchObject({
      kind: "archive",
      archive_artifact_id: "src-9",
      entry: "billing.py",
      env_values: { BILLING_API_KEY: "sk-billing" },
    });
    expect(mockConnect.mock.calls[0][0].required_env_names).toEqual([
      "BILLING_API_KEY",
    ]);
  });

  it("sends no required names when the scan lists none", () => {
    startAt({
      status: "completed",
      agents: [
        { name: "x", subfolder: "", entry: "x.py", envNames: ["X_KEY"] },
        { name: "y", subfolder: "", entry: "y.py", envNames: [] },
      ],
    });
    pick("x");

    const body = connectBody();
    expect(body).not.toHaveProperty("required_env_names");
    expect(body).not.toHaveProperty("required_env_choices");
  });

  it("marks the scan's one-of group before preflight and sends it on connect", () => {
    startAt({
      status: "completed",
      agents: [
        {
          name: "desk",
          subfolder: "",
          entry: "desk.py",
          envNames: ["AGENTCC_API_KEY", "OPENAI_API_KEY", "LOG_LEVEL"],
          requiredEnvNames: [],
          requiredEnvChoices: [["AGENTCC_API_KEY", "OPENAI_API_KEY"]],
        },
        { name: "y", subfolder: "", entry: "y.py", envNames: [] },
      ],
    });
    pick("desk");
    fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));

    ["AGENTCC_API_KEY", "OPENAI_API_KEY"].forEach((name) => {
      expect(
        within(screen.getByTestId(`env-row-${name}`)).queryByTestId(
          "required-mark",
        ),
      ).toBeNull();
      expect(screen.getByTestId(`env-choice-${name}`)).toHaveTextContent(
        "One of AGENTCC_API_KEY or OPENAI_API_KEY is needed.",
      );
    });
    expect(screen.getByTestId("env-required-count")).toHaveTextContent(
      "0 of 1 required set",
    );
    expect(
      screen.getByRole("button", { name: /^Connect agent/ }),
    ).toBeEnabled();

    fireEvent.change(screen.getByTestId("env-value-OPENAI_API_KEY"), {
      target: { value: "sk-desk" },
    });
    expect(screen.getByTestId("env-required-count")).toHaveTextContent(
      "1 of 1 required set",
    );
    fireEvent.click(screen.getByRole("button", { name: /^Connect agent/ }));

    const body = mockConnect.mock.calls[0][0];
    expect(body.required_env_choices).toEqual([
      ["AGENTCC_API_KEY", "OPENAI_API_KEY"],
    ]);
    expect(body.env_values).toEqual({ OPENAI_API_KEY: "sk-desk" });
    expect(body).not.toHaveProperty("required_env_names");
  });

  it("connects with a warning when only the keys failed preflight", () => {
    startAt({
      status: "completed",
      agents: [
        { name: "x", subfolder: "", entry: "x.py", envNames: ["X_KEY"] },
        { name: "y", subfolder: "", entry: "y.py", envNames: [] },
      ],
    });
    pick("x");
    checkState.ready = false;
    checkState.status = "done";
    checkState.keys = keyGate(
      keyReport(
        [xKeyProbe({ retryable: true })],
        [{ id: "credentials_valid", status: "failed", missing: [] }],
      ),
    );

    const body = connectBody();

    expect(screen.getByTestId("keys-not-checked")).toHaveTextContent(
      "Keys not checked: X_KEY. We couldn't verify them with the provider. You can still continue.",
    );
    expect(body).toMatchObject({ entry: "x.py" });
  });

  const toDetailsWith = (keys) => {
    startAt({
      status: "completed",
      agents: [
        { name: "x", subfolder: "", entry: "x.py", envNames: [] },
        { name: "y", subfolder: "", entry: "y.py", envNames: [] },
      ],
    });
    pick("x");
    checkState.ready = false;
    checkState.status = "done";
    checkState.keys = keys;
    fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));
  };

  it("keeps Connect off and names the key the provider rejected", () => {
    toDetailsWith(
      keyGate(
        keyReport(
          [xKeyProbe({ rejected: true })],
          [{ id: "credentials_valid", status: "failed", missing: ["X_KEY"] }],
        ),
      ),
    );

    expect(
      screen.getByRole("button", { name: /^Connect agent/ }),
    ).toBeDisabled();
    expect(
      screen.getByText("OpenAI rejected X_KEY. Paste a new value."),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("keys-not-checked")).toBeNull();
  });

  it("keeps Connect off and names the required key that is missing", () => {
    toDetailsWith(
      keyGate(
        keyReport(
          [],
          [
            {
              id: "credentials_present",
              status: "failed",
              missing: ["X_KEY"],
            },
          ],
          [{ environment_name: "X_KEY", required: true, status: "missing" }],
        ),
      ),
    );

    expect(
      screen.getByRole("button", { name: /^Connect agent/ }),
    ).toBeDisabled();
    expect(
      screen.getByText("Add the required keys to connect and build: X_KEY"),
    ).toBeInTheDocument();
  });

  it("keeps Connect off when more than the keys failed preflight", () => {
    startAt({
      status: "completed",
      agents: [
        { name: "x", subfolder: "", entry: "x.py", envNames: [] },
        { name: "y", subfolder: "", entry: "y.py", envNames: [] },
      ],
    });
    pick("x");
    checkState.ready = false;
    checkState.status = "done";
    fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));

    expect(screen.queryByTestId("keys-not-checked")).toBeNull();
    expect(
      screen.getByRole("button", { name: /^Connect agent/ }),
    ).toBeDisabled();
  });

  it("lists the agents under the folder as soon as it is uploaded", async () => {
    mockUpload.mockResolvedValueOnce({ source_id: "src-9" });
    renderUpload();

    pickFolder("support-agent");
    await waitFor(() => expect(startScanState.mutate).toHaveBeenCalledTimes(1));
    const [source, callbacks] = startScanState.mutate.mock.calls[0];
    expect(source).toEqual({ kind: "archive", archive_artifact_id: "src-9" });
    expect(screen.queryByRole("button", { name: "Find agents" })).toBeNull();

    scanState.data = {
      status: "completed",
      agents: [
        { name: "support", subfolder: "", entry: "agent.py", envNames: [] },
      ],
    };
    act(() => callbacks.onSuccess({ id: "scan-9" }));

    expect(screen.getByTestId("connect-upload-dropzone")).toBeInTheDocument();
    const next = screen.getByRole("button", { name: /^Continue/ });
    expect(next).toBeEnabled();
    fireEvent.click(next);
    expect(
      screen.getByRole("button", { name: /^Connect agent/ }),
    ).toBeInTheDocument();
  });

  it("says why the scan couldn't start and tries it again", async () => {
    mockUpload.mockResolvedValueOnce({ source_id: "src-9" });
    renderUpload();

    pickFolder("support-agent");
    await waitFor(() => expect(startScanState.mutate).toHaveBeenCalledTimes(1));
    act(() =>
      startScanState.mutate.mock.calls[0][1].onError({
        response: { data: { detail: "The scan service is busy." } },
      }),
    );

    expect(screen.getByTestId("scan-start-error")).toHaveTextContent(
      "The scan service is busy.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(startScanState.mutate).toHaveBeenCalledTimes(2);
  });

  it("opens a draft saved on the old agents step on the same screen", () => {
    scanState.data = {
      status: "completed",
      agents: [
        { name: "support", subfolder: "", entry: "agent.py", envNames: [] },
      ],
    };
    sessionStorage.setItem(
      "agents.connect.upload.draft",
      JSON.stringify({ stage: "agents", folder: FOLDER, scanId: "scan-1" }),
    );
    renderUpload();

    expect(startScanState.mutate).not.toHaveBeenCalled();
    expect(screen.getByTestId("found-agent-support")).toBeInTheDocument();
    expect(screen.getByTestId("connect-upload-dropzone")).toBeInTheDocument();
  });

  it("drops one agent's preflight-required values once another is picked", () => {
    const agents = [
      {
        name: "support",
        subfolder: "",
        entry: "support.py",
        envNames: ["S_KEY"],
      },
      {
        name: "billing",
        subfolder: "",
        entry: "billing.py",
        envNames: ["B_KEY"],
      },
    ];
    scanState.data = { status: "found", agents };
    checkState.result = {
      ready_to_submit: false,
      credentials: {
        requirements: [
          {
            environment_name: "ONLY_FOR_SUPPORT",
            required: true,
            status: "missing",
          },
        ],
        probe: [],
      },
    };
    sessionStorage.setItem(
      "agents.connect.upload.draft",
      JSON.stringify({
        stage: "details",
        folder: FOLDER,
        scanId: "scan-1",
        picked: agents[0],
        name: "support-agent",
      }),
    );
    renderUpload();
    expect(screen.getByTestId("env-row-ONLY_FOR_SUPPORT")).toBeInTheDocument();
    resetClears.on = true;

    fireEvent.click(screen.getAllByText("Change")[0]);
    expect(checkState.reset).toHaveBeenCalled();
    pick("billing");
    fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));

    expect(screen.getByTestId("env-row-B_KEY")).toBeInTheDocument();
    expect(screen.queryByTestId("env-row-ONLY_FOR_SUPPORT")).toBeNull();
  });

  it("uploads a credential file and submits its ref on upload connect", () => {
    const ref = {
      manager: "platform-vault",
      key: "harness-google-adc-upload",
      version: "1",
      purpose: "target_provider",
    };
    mockUploadSecretFile.mockImplementation((_arg, { onSuccess }) =>
      onSuccess({
        name: "gcp-key.json",
        size: 64,
        environment_name: "GOOGLE_APPLICATION_CREDENTIALS_JSON",
        secret_ref: ref,
      }),
    );

    startAt({
      status: "completed",
      agents: [
        { name: "support", subfolder: "", entry: "agent.py", envNames: [] },
      ],
    });
    pick("support");
    fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));

    const file = new File(['{"type":"service_account"}'], "gcp-key.json", {
      type: "application/json",
    });
    fireEvent.change(screen.getByTestId("credential-file-input"), {
      target: { files: [file] },
    });

    expect(screen.getByTestId("credential-file-row")).toHaveTextContent(
      "gcp-key.json",
    );
    fireEvent.click(screen.getByRole("button", { name: /^Connect agent/ }));
    expect(mockConnect.mock.calls[0][0].files).toEqual([ref]);
  });

  it("keeps Connect agent in the bottom footer with preflight above it, after the fields", () => {
    startAt({ status: "completed", agents: [] });
    fireEvent.click(screen.getByText("Connect the uploaded folder anyway"));
    fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));

    const footer = screen.getByTestId("form-footer");
    expect(footer).toContainElement(
      screen.getByRole("button", { name: /^Connect agent/ }),
    );
    expect(
      within(footer).getByRole("button", { name: /^Back/ }),
    ).toBeInTheDocument();
    expect(footer.parentElement.lastElementChild).toBe(footer);

    const preflight = screen.getByTestId("preflight-row");
    expect(footer).not.toContainElement(preflight);
    expect(
      within(preflight).getByRole("button", { name: "Run preflight" }),
    ).toBeEnabled();

    const follows = (a, b) =>
      Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
    const source = screen.getByTestId("form-source-line");
    const name = screen.getByPlaceholderText("Support agent");
    const tracing = screen.getByTestId("connect-tracing-project-line");
    expect(source).toHaveTextContent("support-agent · Change");
    expect(follows(source, name)).toBe(true);
    expect(follows(name, tracing)).toBe(true);
    expect(follows(tracing, preflight)).toBe(true);
    expect(follows(preflight, footer)).toBe(true);
  });

  it("renders LangGraph.js, 6 tools, AGENTCC env fields, and instrumented tracing copy while keeping manual fallback uninstrumented", () => {
    startAt({
      status: "found",
      agents: [
        {
          name: "recruiting-screener-langchain",
          subfolder: "",
          entry: "src/main.ts",
          framework: { name: "langgraph", version: null, label: null },
          confidence: "high",
          estimates: { tools: 6, prompt_files: 0 },
          envNames: ["AGENTCC_MODEL", "AGENTCC_API_KEY", "AGENTCC_BASE_URL"],
          requiredEnvNames: ["AGENTCC_API_KEY"],
          instrumentation: "traceai",
        },
      ],
    });

    const card = screen.getByTestId(
      "found-agent-recruiting-screener-langchain",
    );
    expect(card).toHaveTextContent("LangGraph.js");
    expect(card).toHaveTextContent(
      "about 6 tools · 0 prompt files · high confidence",
    );

    pick("recruiting-screener-langchain");
    fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));

    expect(screen.getByTestId("env-row-AGENTCC_MODEL")).toBeInTheDocument();
    expect(screen.getByTestId("env-row-AGENTCC_API_KEY")).toBeInTheDocument();
    expect(screen.getByTestId("env-row-AGENTCC_BASE_URL")).toBeInTheDocument();

    const tracing = screen.getByTestId("connect-tracing-project-line");
    expect(tracing).toHaveTextContent(
      "Its code already uses traceAI. Pick the project it sends to, or create a new one, support-agent.",
    );
    expect(tracing).not.toHaveTextContent("Traces go to a new project");
    expect(tracing).not.toHaveTextContent("Its code doesn't send traces yet");

    fireEvent.click(screen.getByRole("button", { name: /^Back/ }));
    fireEvent.click(screen.getByText("Connect the uploaded folder anyway"));
    fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));
    expect(
      screen.getByTestId("connect-tracing-project-line"),
    ).toHaveTextContent("Its code doesn't send traces yet");
  });

  const SERVER_SCAN = {
    status: "completed",
    agents: [
      {
        name: "api",
        subfolder: "",
        entry: "src/main.ts",
        entryOptions: [
          { path: "src/main.ts", reason: "picked" },
          { path: "src/server.ts", reason: "start_command" },
          { path: "src/app.ts", reason: "serves" },
        ],
        envNames: [],
      },
    ],
  };

  const toEntry = () => {
    pick("api");
    fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));
    return within(screen.getByTestId("entry-picker")).getByRole("combobox");
  };

  it("shows the scan's entry and lists the others it found, with why", () => {
    startAt(SERVER_SCAN);
    const input = toEntry();

    expect(screen.getByTestId("form-source-line")).toHaveTextContent(
      "support-agent · src/main.ts · Change",
    );
    expect(input).toHaveValue("src/main.ts");
    fireEvent.mouseDown(input);
    const options = screen.getAllByRole("option");
    expect(options.map((option) => option.textContent)).toEqual([
      "src/main.tspicked by the scan",
      "src/server.tsDockerfile start command",
      "src/app.tsserves requests",
    ]);
  });

  it("connects the entry file picked from the list", () => {
    startAt(SERVER_SCAN);
    const input = toEntry();
    fireEvent.mouseDown(input);
    fireEvent.click(screen.getByRole("option", { name: /src\/server\.ts/ }));

    expect(screen.getByTestId("form-source-line")).toHaveTextContent(
      "support-agent · src/server.ts · Change",
    );
    fireEvent.click(screen.getByRole("button", { name: /^Connect agent/ }));
    expect(mockConnect.mock.calls[0][0]).toMatchObject({
      archive_artifact_id: "src-1",
      entry: "src/server.ts",
    });
  });

  it.each(["bin/run.ts", "../server.ts", "/src/server.ts", ""])(
    "keeps the scan's entry when %j is typed instead of picked",
    (typed) => {
      startAt(SERVER_SCAN);
      const input = toEntry();
      fireEvent.change(input, { target: { value: typed } });

      fireEvent.click(screen.getByRole("button", { name: "Run preflight" }));
      expect(checkState.run).toHaveBeenCalledWith(
        expect.objectContaining({ entry: "src/main.ts" }),
      );
      fireEvent.click(screen.getByRole("button", { name: /^Connect agent/ }));
      expect(mockConnect.mock.calls[0][0].entry).toBe("src/main.ts");
    },
  );

  it("hands the picked agent's entry options to the build form", () => {
    const onComplete = vi.fn();
    startAt(SERVER_SCAN, {
      onComplete,
      draftKey: "agents.connect.upload.draft",
    });
    pick("api");
    fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));

    expect(onComplete).toHaveBeenCalledWith(
      expect.objectContaining({
        entry: "src/main.ts",
        entryOptions: SERVER_SCAN.agents[0].entryOptions,
      }),
    );
  });

  it("auto-selects a sole detected agent on a scan handed off through a draft and enables Continue", () => {
    scanState.data = { status: "running", agents: [] };
    sessionStorage.setItem(
      "agents.connect.upload.draft",
      JSON.stringify({
        stage: "agents",
        folder: { ...FOLDER, kind: "zip", name: "support-agent.zip" },
        scanId: "scan-handoff-1",
      }),
    );
    const { rerender } = renderUpload();

    expect(screen.getByRole("button", { name: /^Continue/ })).toBeDisabled();

    scanState.data = {
      status: "completed",
      agents: [
        { name: "support", subfolder: "", entry: "agent.py", envNames: [] },
      ],
    };
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    rerender(
      <QueryClientProvider client={client}>
        <UploadConnectFlow />
      </QueryClientProvider>,
    );

    expect(screen.getByRole("radio", { name: "support" })).toBeChecked();
    expect(screen.getByRole("button", { name: /^Continue/ })).toBeEnabled();
  });

  it("keeps Continue disabled on a handed-off draft scan with two agents until one is picked", () => {
    scanState.data = SUPPORT_AND_BILLING;
    sessionStorage.setItem(
      "agents.connect.upload.draft",
      JSON.stringify({
        stage: "agents",
        folder: { ...FOLDER, kind: "zip", name: "multi-agent.zip" },
        scanId: "scan-handoff-2",
      }),
    );
    renderUpload();

    expect(screen.getByRole("radio", { name: "support" })).not.toBeChecked();
    expect(screen.getByRole("radio", { name: "billing" })).not.toBeChecked();
    expect(screen.getByRole("button", { name: /^Continue/ })).toBeDisabled();

    pick("billing");
    expect(screen.getByRole("button", { name: /^Continue/ })).toBeEnabled();
  });

  it("keeps the empty state and Continue disabled on a handed-off draft scan with zero agents", () => {
    scanState.data = { status: "completed", agents: [] };
    sessionStorage.setItem(
      "agents.connect.upload.draft",
      JSON.stringify({
        stage: "agents",
        folder: { ...FOLDER, kind: "zip", name: "empty-agent.zip" },
        scanId: "scan-handoff-0",
      }),
    );
    renderUpload();

    expect(
      screen.getByText("We found no agent in this source"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^Continue/ })).toBeDisabled();
  });

  it("does not re-select a sole agent when a restored draft already chose manual mode", () => {
    scanState.data = {
      status: "completed",
      agents: [
        { name: "support", subfolder: "", entry: "agent.py", envNames: [] },
      ],
    };
    sessionStorage.setItem(
      "agents.connect.upload.draft",
      JSON.stringify({
        stage: "pick",
        folder: FOLDER,
        scanId: "scan-manual-1",
        manual: true,
      }),
    );
    renderUpload();

    fireEvent.click(screen.getByText("Back to the agents we found"));

    expect(screen.getByRole("radio", { name: "support" })).not.toBeChecked();
    expect(screen.getByRole("button", { name: /^Continue/ })).toBeDisabled();
  });

  it("uses the server uploadedName for the build drawer default name while keeping folderName intact", () => {
    const onComplete = vi.fn();
    scanState.data = {
      status: "completed",
      agents: [
        { name: "detected", subfolder: "", entry: "agent.py", envNames: [] },
      ],
    };
    sessionStorage.setItem(
      "agents.connect.upload.draft",
      JSON.stringify({
        stage: "agents",
        folder: {
          ...FOLDER,
          kind: "zip",
          name: "returns-agent.zip",
          uploadedName: "returns-agent",
        },
        scanId: "scan-zip-name",
      }),
    );
    renderUpload({ onComplete, draftKey: "agents.connect.upload.draft" });

    fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));

    expect(onComplete).toHaveBeenCalledWith(
      expect.objectContaining({
        name: "returns-agent",
        folderName: "returns-agent.zip",
      }),
    );
  });

  it("uses server uploadedName on standalone connect and preserves a user-edited name across Back and Continue", () => {
    scanState.data = {
      status: "completed",
      agents: [
        { name: "detected", subfolder: "", entry: "agent.py", envNames: [] },
      ],
    };
    sessionStorage.setItem(
      "agents.connect.upload.draft",
      JSON.stringify({
        stage: "agents",
        folder: {
          ...FOLDER,
          kind: "zip",
          name: "MY-AGENT.ZIP",
          uploadedName: "MY-AGENT",
        },
        scanId: "scan-upper-zip",
      }),
    );
    renderUpload();

    fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));
    const nameInput = screen.getByPlaceholderText("Support agent");
    expect(nameInput).toHaveValue("MY-AGENT");
    expect(screen.getByTestId("form-source-line")).toHaveTextContent(
      "MY-AGENT.ZIP · agent.py",
    );

    fireEvent.change(nameInput, { target: { value: "Custom support name" } });
    fireEvent.click(screen.getByRole("button", { name: /^Back/ }));
    fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));

    expect(screen.getByPlaceholderText("Support agent")).toHaveValue(
      "Custom support name",
    );
  });

  it("preserves a plain folder literally named release.zip in the default name", () => {
    const onComplete = vi.fn();
    scanState.data = {
      status: "completed",
      agents: [
        { name: "detected", subfolder: "", entry: "agent.py", envNames: [] },
      ],
    };
    sessionStorage.setItem(
      "agents.connect.upload.draft",
      JSON.stringify({
        stage: "agents",
        folder: {
          ...FOLDER,
          kind: "folder",
          name: "release.zip",
          uploadedName: "release.zip",
        },
        scanId: "scan-folder-dotzip",
      }),
    );
    renderUpload({ onComplete, draftKey: "agents.connect.upload.draft" });

    fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));

    expect(onComplete).toHaveBeenCalledWith(
      expect.objectContaining({
        name: "release.zip",
        folderName: "release.zip",
      }),
    );
  });

  it("auto-selects a sole agent and uses server uploaded.name when a ZIP is picked directly in the drawer", async () => {
    const onComplete = vi.fn();
    mockUpload.mockResolvedValue({
      source_id: "src-direct-zip",
      name: "direct-agent",
      file_count: 3,
      total_bytes: 256,
    });
    startScanState.mutate = (_source, { onSuccess }) =>
      onSuccess({ id: "scan-direct-zip" });
    scanState.data = {
      status: "completed",
      agents: [
        { name: "direct", subfolder: "", entry: "agent.py", envNames: [] },
      ],
    };
    const { container } = renderUpload({ onComplete });
    const zipInput = container.querySelector(
      'input[type="file"][accept*=".zip"]',
    );

    fireEvent.change(zipInput, {
      target: {
        files: [
          new File(["PK"], "direct-agent.zip", { type: "application/zip" }),
        ],
      },
    });

    await waitFor(() =>
      expect(screen.getByRole("radio", { name: "direct" })).toBeChecked(),
    );
    expect(screen.getByRole("button", { name: /^Continue/ })).toBeEnabled();

    fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));

    expect(onComplete).toHaveBeenCalledWith(
      expect.objectContaining({
        name: "direct-agent",
        folderName: "direct-agent.zip",
      }),
    );
  });

  it("locks upload and Continue with ViewerLock for Viewers", async () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canCreate: false,
      canEdit: false,
      canRun: false,
    });
    renderUpload();

    expect(screen.getByTestId("connect-upload-dropzone")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Choose a ZIP" })).toBeDisabled();
    const continueBtn = screen.getByRole("button", { name: /^Continue/ });
    expect(continueBtn).toBeDisabled();
    fireEvent.mouseOver(continueBtn.parentElement);
    expect(
      await screen.findByText("You don't have permission to connect agents."),
    ).toBeInTheDocument();
  });
});

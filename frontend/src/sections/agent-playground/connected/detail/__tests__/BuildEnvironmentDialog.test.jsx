import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import * as epoch from "src/hooks/useEpochSocket";
import { topicWaits } from "src/sections/simulate/environments/workspace/__tests__/topicWaits";
import { readReturnToTopic } from "src/sections/simulate/environments/workspace/returnToTopic";
import BuildEnvironmentDialog from "../BuildEnvironmentDialog";

const mockNavigate = vi.fn();
const mockSnackbar = vi.fn();
const mockCreateJob = vi.fn();
const preflight = { current: {}, byVersion: {} };
const pickedVersions = { current: [] };
const defaultVersions = [
  {
    id: "v1",
    version_number: 1,
    version_name_display: "v1",
    is_active: true,
    preflight_status: "passed",
    source: { kind: "github", repository: "acme/agent" },
  },
];
const versionsPage = {
  results: null,
  hasNextPage: false,
  isFetching: false,
  fetchNextPage: vi.fn(),
  refetch: vi.fn(),
  options: null,
  asked: null,
};

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mockNavigate,
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  useSnackbar: () => ({ enqueueSnackbar: mockSnackbar }),
}));

vi.mock("src/api/agent-definition/agent-definition-version", () => ({
  useAgentDefinitionVersions: (options) => {
    versionsPage.options = options;
    versionsPage.asked = options;
    return {
      data: {
        pages: [
          {
            results: versionsPage.results ?? [
              ...defaultVersions,
              ...pickedVersions.current,
            ],
          },
        ],
      },
      hasNextPage: versionsPage.hasNextPage,
      isFetching: versionsPage.isFetching,
      isFetchingNextPage: false,
      fetchNextPage: versionsPage.fetchNextPage,
      refetch: versionsPage.refetch,
    };
  },
}));

const auth = vi.hoisted(() => ({ role: "Owner" }));
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => auth }));

vi.mock(
  "src/api/simulate-environments/environments",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useUploadSecretFile: () => ({
      mutate: (_vars, { onSuccess }) =>
        onSuccess({
          secret_ref: "ref-1",
          environment_name: "GOOGLE_APPLICATION_CREDENTIALS_JSON",
          name: "sa.json",
          size: 2,
        }),
      isPending: false,
      isError: false,
    }),
  }),
);

const agentDetail = { current: null, isLoading: false };
const versionValues = { current: undefined };
const savedVersions = {};
const mockChangeVersion = vi.fn();
const mockPreflightArgs = vi.fn();
const mockLinkMutate = vi.fn();
const mockObsMutate = vi.fn();
const mockFetchDetailRaw = vi.fn();
const mockRetry = vi.fn();
const mockFoundCheck = vi.fn();
vi.mock("src/api/agents/agentConnect", async (importOriginal) => ({
  ...(await importOriginal()),
  useFoundCheck: () => ({ mutate: mockFoundCheck, isPending: false }),
}));
vi.mock("src/api/agents/agentDetail", async (importOriginal) => ({
  ...(await importOriginal()),
  fetchAgentDetailRaw: (...args) => mockFetchDetailRaw(...args),
  useAgentVersion: (agentId, versionId) => ({
    data: savedVersions[versionId],
  }),
  useAgentDetail: (agentId, { enabled = true } = {}) => ({
    data: enabled ? agentDetail.current : undefined,
    isLoading: enabled ? agentDetail.isLoading : false,
  }),
  useAgentVersionValues: () => ({ data: versionValues.current }),
  useChangeVersion: () => ({ mutate: mockChangeVersion, isPending: false }),
  useRetryVersion: () => ({ mutate: mockRetry, isPending: false }),
  useBuildPreflight: (...args) => {
    mockPreflightArgs(...args);
    return preflight.byVersion[args[1]] ?? preflight.current;
  },
  useLinkObserveProject: () => ({ mutate: mockLinkMutate, isPending: false }),
  useSetObservability: () => ({ mutate: mockObsMutate, isPending: false }),
}));

vi.mock("src/api/project/observe-project-list", () => ({
  fetchAllObserveProjects: () =>
    Promise.resolve([
      { id: "p-free", name: "unlinked-proj", linked_agent: null },
      {
        id: "p-owned",
        name: "other-proj",
        linked_agent: { id: "a-other", name: "Other bot" },
      },
    ]),
}));

const mintKey = vi.fn(() => "key-1");
vi.mock("src/api/harness/harness", () => ({
  createHarnessJob: (...args) => mockCreateJob(...args),
  harnessIdempotencyKey: () => mintKey(),
}));

const AGENT = {
  id: "a1",
  name: "Support",
  activeVersionId: "v1",
  observeProject: { id: "p-1", name: "support" },
};

const renderDialog = (onClose = vi.fn(), agent = AGENT) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <BuildEnvironmentDialog agent={agent} open onClose={onClose} />
    </QueryClientProvider>,
  );
  return onClose;
};

const buildButton = () =>
  screen.getByRole("button", { name: "Build environment" });

const expectSubmitTooltip = async (expected) => {
  const wrapper = buildButton().parentElement;
  expect(wrapper).not.toBeNull();
  fireEvent.mouseOver(wrapper);
  expect(await screen.findByRole("tooltip")).toHaveTextContent(expected);
};

beforeEach(() => {
  versionsPage.results = null;
  versionsPage.hasNextPage = false;
  versionsPage.isFetching = false;
  versionsPage.fetchNextPage = vi.fn();
  versionsPage.refetch = vi.fn();
  versionsPage.options = null;
  versionsPage.asked = null;
  mockNavigate.mockReset();
  mockSnackbar.mockReset();
  auth.role = "Owner";
  mockCreateJob.mockReset();
  mockChangeVersion.mockReset();
  mockPreflightArgs.mockReset();
  mockLinkMutate.mockReset();
  mockObsMutate.mockReset();
  mockFetchDetailRaw.mockReset();
  mockRetry.mockReset();
  mockFoundCheck.mockReset();
  agentDetail.current = null;
  agentDetail.isLoading = false;
  versionValues.current = undefined;
  preflight.byVersion = {};
  pickedVersions.current = [];
  mintKey.mockClear();
  for (const id of Object.keys(savedVersions)) delete savedVersions[id];
});

describe("BuildEnvironmentDialog", () => {
  it("renders the compact title without subtitle, quick-count chips, parallelism, or bottom callout", () => {
    preflight.current = {
      data: {
        ok: true,
        checks: [{ name: "version", status: "ok", message: "v1 is ready" }],
      },
    };
    renderDialog();

    expect(
      screen.getByText("Build an environment for Support"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/We read Support/)).toBeNull();
    expect(screen.queryByText(/Parallel worlds/i)).toBeNull();
    expect(
      screen.queryByText(/One environment per materially different setup/i),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Copy as command" }),
    ).toBeNull();
    expect(screen.queryByTestId("build-env-reason")).toBeNull();
  });

  it("reads the versions again while another environment reads one, with the live socket connected", () => {
    preflight.current = {
      data: {
        ok: true,
        checks: [{ name: "version", status: "ok", message: "v1 is ready" }],
      },
    };
    const socket = vi.spyOn(epoch, "useEpochSocket").mockReturnValue({
      connected: true,
      workspaceConnected: true,
    });
    try {
      renderDialog();
      // The update sent when that reading ends names the environment, not this
      // agent, so none brings the version back here.
      const every = (reading_environment) =>
        versionsPage.options.refetchInterval({
          state: {
            data: {
              pages: [
                {
                  results: [{ ...defaultVersions[0], reading_environment }],
                },
              ],
            },
          },
        });
      expect(every({ id: "env-1", name: "Checkout read" })).toBe(5000);
      expect(every(null)).toBe(false);
    } finally {
      socket.mockRestore();
    }
  });

  it("does not double the environment suffix when the agent name already ends with environment", () => {
    preflight.current = {
      data: {
        ok: true,
        checks: [{ name: "version", status: "ok", message: "v1 is ready" }],
      },
    };
    renderDialog(vi.fn(), { ...AGENT, name: "Support environment" });

    expect(screen.getByDisplayValue("Support environment")).toBeInTheDocument();
    expect(
      screen.queryByDisplayValue("Support environment environment"),
    ).toBeNull();
  });

  it("shows compact loading preflight card while checking", () => {
    preflight.current = { isLoading: true };
    renderDialog();
    expect(screen.getByTestId("build-env-preflight-loading")).toHaveTextContent(
      "Checking the source and credentials…",
    );
    expect(buildButton()).toBeDisabled();
  });

  it("gives a failed reading and the found check their next step", () => {
    savedVersions["v9"] = {
      id: "v9",
      label: "v9",
      check: "failed",
      checkFailure: {
        code: "agent_reading_call_limit",
        message: "We stopped reading this agent",
        retryable: false,
        missing: [],
        invalid: [],
        files: [],
      },
    };
    preflight.current = {
      data: {
        ok: false,
        version_id: "v9",
        checks: [
          {
            name: "version",
            status: "blocked",
            message: "v9 check failed: We stopped reading this agent",
          },
          {
            name: "found_check",
            status: "pending",
            message: "check what we found about this agent first",
          },
        ],
      },
    };
    renderDialog();

    const card = screen.getByTestId("build-env-preflight");
    expect(card).toHaveTextContent(
      "Reading this agent took too many steps and was stopped before anything was saved.",
    );
    expect(card).toHaveTextContent(
      "Once v9 reads without errors, check what we found on the Definition tab.",
    );
    fireEvent.click(within(card).getByRole("button", { name: "Retry read" }));
    expect(mockRetry).toHaveBeenCalledWith(
      { versionId: "v9" },
      expect.any(Object),
    );
  });

  it("won't build when the preflight finds a problem, explains via button tooltip, and re-runs", async () => {
    const refetch = vi.fn();
    preflight.current = {
      data: {
        ok: false,
        checks: [
          { name: "version", status: "ok", message: "v1 is ready" },
          { name: "code", status: "failed", message: "No code is stored" },
        ],
      },
      refetch,
    };
    renderDialog();

    const card = screen.getByTestId("build-env-preflight");
    expect(card).toHaveTextContent("Needs attention: 1 of 2 checks failed");
    expect(card).toHaveTextContent("No code is stored");
    expect(card).toHaveTextContent("Verified");
    expect(card).toHaveTextContent("Failed");
    expect(buildButton()).toBeDisabled();

    await expectSubmitTooltip("Fix what the preflight found first");

    fireEvent.click(within(card).getByRole("button", { name: "Re-run" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it("shows In progress and Pending states instead of red Failed when v1 code reading is still running", async () => {
    preflight.current = {
      data: {
        ok: false,
        checks: [
          {
            name: "version",
            status: "in_progress",
            message:
              "v1 is still checking. Wait for the check to pass before building.",
          },
          {
            name: "code",
            status: "ok",
            message:
              "the commit is pinned; its code is fetched on the first build",
          },
          {
            name: "credentials",
            status: "ok",
            message: "0 credential names come from the version",
          },
          {
            name: "found_check",
            status: "pending",
            message: "check what we found about this agent first",
          },
        ],
      },
    };
    renderDialog();

    const card = screen.getByTestId("build-env-preflight");
    expect(card).toHaveTextContent("Checks in progress: 2 of 4 checks pending");
    expect(card).not.toHaveTextContent("Needs attention");
    expect(card).not.toHaveTextContent("Failed");
    expect(within(card).getByText("In progress")).toBeInTheDocument();
    expect(within(card).getByText("Pending")).toBeInTheDocument();
    expect(within(card).getAllByText("Verified")).toHaveLength(2);
    expect(
      within(card).queryByRole("button", { name: "Looks right" }),
    ).not.toBeInTheDocument();
    expect(buildButton()).toBeDisabled();
    await expectSubmitTooltip("Wait for the checks to finish first");
  });

  it("lets an editor confirm the found check inside the dialog", async () => {
    savedVersions.v1 = { id: "v1", label: "v1", check: "passed" };
    preflight.current = {
      data: {
        ok: false,
        version_id: "v1",
        checks: [
          { name: "version", status: "ok", message: "v1 is ready" },
          {
            name: "code",
            status: "ok",
            message: "the commit's code is stored",
          },
          {
            name: "credentials",
            status: "ok",
            message: "0 credential names come from the version",
          },
          {
            name: "found_check",
            status: "pending",
            message: "check what we found about this agent first",
          },
        ],
      },
    };
    renderDialog();

    const card = screen.getByTestId("build-env-preflight");
    expect(card).toHaveTextContent("Needs your confirmation");
    expect(card).not.toHaveTextContent("Failed");
    expect(card).toHaveTextContent(
      "Confirm the entry, prompt, tools and model we found.",
    );
    expect(buildButton()).toBeDisabled();
    await expectSubmitTooltip("Confirm what we found first");
    expect(
      within(card).getByRole("link", { name: "Review what we found" }),
    ).toBeInTheDocument();
    fireEvent.click(within(card).getByRole("button", { name: "Looks right" }));
    expect(mockFoundCheck).toHaveBeenCalledTimes(1);
  });

  it("shows the message when confirming the found check fails", () => {
    savedVersions.v1 = { id: "v1", label: "v1", check: "passed" };
    preflight.current = {
      data: {
        ok: false,
        version_id: "v1",
        checks: [
          { name: "version", status: "ok", message: "v1 is ready" },
          {
            name: "found_check",
            status: "pending",
            message: "check what we found about this agent first",
          },
        ],
      },
    };
    renderDialog();

    fireEvent.click(
      within(screen.getByTestId("build-env-preflight")).getByRole("button", {
        name: "Looks right",
      }),
    );
    const failure = new Error("Could not confirm");
    mockFoundCheck.mock.calls[0][1].onError(failure);
    expect(mockSnackbar).toHaveBeenCalledWith(errorMessage(failure), {
      variant: "error",
    });
  });

  it("shows a viewer who has to confirm instead of a button", () => {
    auth.role = "Viewer";
    savedVersions.v1 = { id: "v1", label: "v1", check: "passed" };
    preflight.current = {
      data: {
        ok: false,
        version_id: "v1",
        checks: [
          { name: "version", status: "ok", message: "v1 is ready" },
          {
            name: "found_check",
            status: "pending",
            message: "check what we found about this agent first",
          },
        ],
      },
    };
    renderDialog();

    const card = screen.getByTestId("build-env-preflight");
    expect(
      within(card).queryByRole("button", { name: "Looks right" }),
    ).not.toBeInTheDocument();
    expect(card).not.toHaveTextContent("Needs your confirmation");
    expect(card).toHaveTextContent("Ask an editor to fix this.");
    expect(
      within(card).getByRole("link", { name: "Review what we found" }),
    ).toBeInTheDocument();
  });

  it("counts only failed checks when a failed check appears alongside a pending check", async () => {
    preflight.current = {
      data: {
        ok: false,
        checks: [
          {
            name: "version",
            status: "blocked",
            message: "v1 check failed. Fix the issue and retry the check.",
          },
          {
            name: "code",
            status: "ok",
            message: "the commit's code is stored",
          },
          {
            name: "credentials",
            status: "ok",
            message: "0 credential names come from the version",
          },
          {
            name: "found_check",
            status: "pending",
            message: "check what we found about this agent first",
          },
        ],
      },
    };
    renderDialog();

    const card = screen.getByTestId("build-env-preflight");
    expect(card).toHaveTextContent("Needs attention: 1 of 4 checks failed");
    expect(within(card).getByText("Failed")).toBeInTheDocument();
    expect(within(card).getByText("Pending")).toBeInTheDocument();
    expect(buildButton()).toBeDisabled();
    await expectSubmitTooltip("Fix what the preflight found first");
  });

  it("shows why the preflight failed and retries it", async () => {
    const refetch = vi.fn();
    preflight.current = {
      isError: true,
      error: { response: { data: { detail: "GitHub is not reachable" } } },
      refetch,
    };
    renderDialog();

    const card = screen.getByTestId("build-env-preflight-error");
    expect(card).toHaveTextContent("GitHub is not reachable");
    expect(buildButton()).toBeDisabled();
    await expectSubmitTooltip("GitHub is not reachable");

    fireEvent.click(within(card).getByRole("button", { name: "Retry" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it("builds from the chosen version with default parallelism=1 and opens the new environment", async () => {
    preflight.current = { data: { ok: true, checks: [] } };
    mockCreateJob.mockResolvedValue({ job: { job_id: "job-9" } });
    const onClose = renderDialog();
    fireEvent.change(
      screen.getByRole("textbox", {
        name: "What should this environment test?",
      }),
      { target: { value: "Check refund eligibility." } },
    );
    expect(screen.getByText("Select Knowledge Base")).toBeInTheDocument();
    topicWaits();
    fireEvent.click(buildButton());

    await waitFor(() => expect(mockNavigate).toHaveBeenCalledTimes(1));
    // The page it opens leads back to the topic that waits for it.
    expect(readReturnToTopic()?.environmentId).toBe("job-9");
    const [payload, key] = mockCreateJob.mock.calls[0];
    expect(payload.test_focus).toBe("Check refund eligibility.");
    expect(payload.runtime).toBeUndefined();
    expect(payload.metadata).toMatchObject({
      agent_definition_id: "a1",
      agent_version_id: "v1",
      name: "Support environment",
    });
    expect(key).toBe("key-1");
    expect(mockNavigate.mock.calls[0][0]).toContain("job-9");
    expect(onClose).toHaveBeenCalled();
  });

  it("sends one build for two clicks in the same tick", async () => {
    preflight.current = { data: { ok: true, checks: [] } };
    mockCreateJob.mockReturnValue(new Promise(() => {}));
    renderDialog();
    const button = buildButton();

    act(() => {
      button.click();
      button.click();
    });

    await waitFor(() => expect(mockCreateJob).toHaveBeenCalled());
    await act(async () => {});
    expect(mockCreateJob).toHaveBeenCalledTimes(1);
  });

  it("keeps one idempotency key for every try while the dialog is open", async () => {
    preflight.current = { data: { ok: true, checks: [] } };
    mintKey.mockReturnValueOnce("key-open").mockReturnValue("key-later");
    mockCreateJob.mockRejectedValue({
      response: { data: { detail: "Usage limit reached" } },
    });
    renderDialog();

    fireEvent.click(buildButton());
    await within(screen.getByRole("dialog")).findByRole("alert");
    await waitFor(() => expect(buildButton()).toBeEnabled());
    fireEvent.click(buildButton());
    await waitFor(() => expect(mockCreateJob).toHaveBeenCalledTimes(2));

    expect(mockCreateJob.mock.calls.map(([, key]) => key)).toEqual([
      "key-open",
      "key-open",
    ]);
  });

  it("retries with a fresh key after the server says the key was spent", async () => {
    preflight.current = { data: { ok: true, checks: [] } };
    mintKey.mockReturnValueOnce("key-open").mockReturnValueOnce("key-fresh");
    mockCreateJob
      .mockRejectedValueOnce({
        error: "idempotency_conflict",
        message: "the idempotency key was already used for a different request",
        statusCode: 409,
      })
      .mockResolvedValueOnce({ job: { job_id: "job-9" } });
    renderDialog();

    fireEvent.click(buildButton());
    expect(
      await within(screen.getByRole("dialog")).findByRole("alert"),
    ).toHaveTextContent(
      "This build was already sent with different settings. Press Build environment again to send it as a new build.",
    );
    await waitFor(() => expect(buildButton()).toBeEnabled());
    fireEvent.click(buildButton());
    await waitFor(() => expect(mockNavigate).toHaveBeenCalledTimes(1));

    expect(mockCreateJob.mock.calls.map(([, key]) => key)).toEqual([
      "key-open",
      "key-fresh",
    ]);
  });

  const WARNING = {
    name: "values",
    status: "warning",
    message: "This version has no value for DB_URL.",
  };
  const anywayButton = () =>
    screen.getByRole("button", { name: "Build anyway" });

  it("builds anyway past a warning, on the click alone", async () => {
    preflight.current = { data: { ok: true, checks: [WARNING] } };
    mockCreateJob.mockResolvedValue({ job: { job_id: "job-9" } });
    renderDialog();

    const card = screen.getByTestId("build-env-preflight");
    expect(card).toHaveTextContent("Ready with warnings");
    expect(card).toHaveTextContent(WARNING.message);
    expect(card).toHaveTextContent("Warning");
    expect(
      screen.queryByRole("button", { name: "Build environment" }),
    ).toBeNull();
    expect(mockCreateJob).not.toHaveBeenCalled();

    fireEvent.click(anywayButton());

    await waitFor(() => expect(mockCreateJob).toHaveBeenCalledTimes(1));
    const [payload] = mockCreateJob.mock.calls[0];
    expect(payload.metadata.agent_version_id).toBe("v1");
  });

  it("builds nothing when a warned build is cancelled", () => {
    preflight.current = { data: { ok: true, checks: [WARNING] } };
    const onClose = renderDialog();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    expect(onClose).toHaveBeenCalledTimes(1);
    expect(mockCreateJob).not.toHaveBeenCalled();
  });

  it("stays disabled when a warning comes with a blocked check", () => {
    preflight.current = {
      data: {
        ok: false,
        checks: [
          WARNING,
          { name: "version", status: "blocked", message: "v2 is pending" },
        ],
      },
    };
    renderDialog();

    expect(screen.queryByRole("button", { name: "Build anyway" })).toBeNull();
    expect(buildButton()).toBeDisabled();
  });

  it("keeps the plain label and shows Ready to build with nothing to warn of", () => {
    preflight.current = {
      data: {
        ok: true,
        checks: [{ name: "version", status: "ok", message: "v1 is ready" }],
      },
    };
    renderDialog();
    const card = screen.getByTestId("build-env-preflight");
    expect(card).toHaveTextContent("Ready to build");
    expect(card).toHaveTextContent("Verified");
    expect(buildButton()).toBeEnabled();
  });

  it("a refused build shows the backend message in the dialog", async () => {
    preflight.current = { data: { ok: true, checks: [] } };
    mockCreateJob.mockRejectedValue({
      statusCode: 409,
      message: "This agent version can't be built from here",
    });
    const onClose = renderDialog();

    fireEvent.click(buildButton());

    expect(
      await within(screen.getByRole("dialog")).findByRole("alert"),
    ).toHaveTextContent("This agent version can't be built from here");
    expect(mockSnackbar).not.toHaveBeenCalled();
    expect(mockNavigate).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("loads older versions from the menu without picking one", () => {
    preflight.current = { data: { ok: true, checks: [] } };
    versionsPage.hasNextPage = true;
    renderDialog();

    fireEvent.mouseDown(screen.getByRole("combobox"));
    fireEvent.click(
      screen.getByRole("option", { name: "Load older versions" }),
    );

    expect(versionsPage.fetchNextPage).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("build-env-version")).toHaveValue("v1");
  });

  const KEY = "ANTHROPIC_API_KEY";
  const rejected = (refetch = vi.fn()) => ({
    data: {
      ok: false,
      invalid: [KEY],
      checks: [
        {
          name: "keys",
          status: "failed",
          message: `The provider rejected ${KEY}`,
        },
      ],
    },
    refetch,
  });

  it("asks for new keys when the provider rejects the stored ones", async () => {
    preflight.current = rejected();
    renderDialog();

    const form = await screen.findByTestId("agent-keys-form");
    expect(within(form).getByLabelText(KEY)).toBeInTheDocument();
    expect(screen.queryByTestId("build-env-managed-keys")).toBeNull();
    expect(buildButton()).toBeDisabled();
  });

  const OPENAI = "OPENAI_API_KEY";
  const GOOGLE = "GOOGLE_APPLICATION_CREDENTIALS_JSON";
  const rejectedAndMissing = () => ({
    data: {
      ok: false,
      invalid: [OPENAI],
      missing: [KEY, GOOGLE],
      credential_files: [GOOGLE],
      checks: [
        {
          name: "keys",
          status: "blocked",
          message: `The provider rejected ${OPENAI}`,
        },
        {
          name: "values",
          status: "warning",
          message: `This version has no value for ${KEY}, ${GOOGLE}`,
        },
      ],
    },
    refetch: vi.fn(),
  });

  it("asks for the rejected key, the missing values and the credential file", async () => {
    const scrolled = vi.fn();
    Element.prototype.scrollIntoView = scrolled;
    preflight.current = rejectedAndMissing();
    renderDialog();

    const form = await screen.findByTestId("agent-keys-form");
    expect(scrolled).toHaveBeenCalledWith({ block: "nearest" });
    const list = within(form).getByTestId("agent-keys-rows");
    expect(
      within(list).queryByRole("button", {
        name: "Save to the agent and continue",
      }),
    ).toBeNull();
    delete Element.prototype.scrollIntoView;
    const rows = within(form).getAllByTestId(/^agent-key-/);
    expect(rows.map((row) => row.dataset.testid)).toEqual([
      `agent-key-${KEY}`,
      `agent-key-${GOOGLE}`,
      `agent-key-${OPENAI}`,
    ]);
    expect(
      within(form).getByLabelText(`Credential file for ${GOOGLE}`),
    ).toHaveAttribute("type", "file");
    expect(form.querySelector(`#agent-key-${GOOGLE}`)).toBeNull();
    expect(within(form).getByLabelText(OPENAI)).toHaveAttribute(
      "type",
      "password",
    );
    expect(within(form).getByLabelText(KEY)).toHaveAttribute(
      "type",
      "password",
    );
  });

  it("saves with only the rejected key filled, and sends an uploaded file", async () => {
    preflight.current = rejectedAndMissing();
    renderDialog();

    const form = await screen.findByTestId("agent-keys-form");
    const save = within(form).getByRole("button", {
      name: "Save to the agent and continue",
    });
    expect(save).toBeDisabled();
    fireEvent.change(within(form).getByLabelText(KEY), {
      target: { value: "sk-other" },
    });
    expect(save).toBeDisabled();
    fireEvent.change(within(form).getByLabelText(KEY), {
      target: { value: "" },
    });
    fireEvent.change(within(form).getByLabelText(OPENAI), {
      target: { value: "sk-new" },
    });
    expect(save).toBeEnabled();
    fireEvent.click(save);
    expect(mockChangeVersion.mock.calls[0][0]).toEqual({
      kind: "credentials",
      secret_values: { [OPENAI]: "sk-new" },
    });

    fireEvent.change(
      within(form).getByLabelText(`Credential file for ${GOOGLE}`),
      { target: { files: [new File(["{}"], "sa.json")] } },
    );
    fireEvent.click(save);
    expect(mockChangeVersion.mock.calls[1][0]).toEqual({
      kind: "credentials",
      secret_values: { [OPENAI]: "sk-new" },
      files: ["ref-1"],
    });
  });

  it("offers the missing values without blocking Build", async () => {
    preflight.current = {
      data: {
        ok: true,
        missing: [KEY, GOOGLE],
        credential_files: [GOOGLE],
        checks: [
          {
            name: "values",
            status: "warning",
            message: `This version has no value for ${KEY}, ${GOOGLE}`,
          },
        ],
      },
    };
    renderDialog();

    const form = await screen.findByTestId("agent-keys-form");
    expect(within(form).getAllByText("Missing")).toHaveLength(2);
    expect(
      within(form).getAllByText(
        "Leave it empty if the agent's Compose file or the test environment supplies it.",
      ),
    ).toHaveLength(2);
    expect(
      within(form).getByText("Update these values to continue"),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Build anyway" })).toBeEnabled();
  });

  it("lists a missing one-of group and still offers Build anyway", async () => {
    preflight.current = {
      data: {
        ok: true,
        missing: ["AGENTCC_API_KEY", "OPENAI_API_KEY"],
        checks: [],
      },
    };
    versionValues.current = {
      missingRequiredChoices: [["AGENTCC_API_KEY", "OPENAI_API_KEY"]],
    };
    renderDialog();

    const form = await screen.findByTestId("agent-keys-form");
    const group = within(form).getByTestId(
      "agent-key-choice-AGENTCC_API_KEY-OPENAI_API_KEY",
    );
    expect(
      within(group).getByText("One of AGENTCC_API_KEY or OPENAI_API_KEY"),
    ).toBeInTheDocument();
    expect(within(group).getByText("Missing")).toBeInTheDocument();
    expect(within(form).queryByTestId("agent-key-AGENTCC_API_KEY")).toBeNull();
    expect(within(form).queryByTestId("agent-key-OPENAI_API_KEY")).toBeNull();
    expect(screen.getByRole("button", { name: "Build anyway" })).toBeEnabled();

    const save = within(form).getByRole("button", {
      name: "Save to the agent and continue",
    });
    expect(save).toBeDisabled();
    fireEvent.change(within(group).getByLabelText("OPENAI_API_KEY"), {
      target: { value: "sk-one" },
    });
    expect(save).toBeEnabled();
    fireEvent.click(save);
    expect(mockChangeVersion.mock.calls[0][0]).toEqual({
      kind: "credentials",
      secret_values: { OPENAI_API_KEY: "sk-one" },
    });
  });

  it("warns of a missing one-of group when the keys form is not shown", () => {
    auth.role = "Viewer";
    preflight.current = { data: { ok: true, checks: [] } };
    versionValues.current = {
      missingRequiredChoices: [["AGENTCC_API_KEY", "OPENAI_API_KEY"]],
    };
    renderDialog();

    expect(screen.queryByTestId("agent-keys-form")).toBeNull();
    expect(screen.getByTestId("build-env-missing-choices")).toHaveTextContent(
      "One of AGENTCC_API_KEY or OPENAI_API_KEY",
    );
  });

  it("asks a phone agent for no tracing project and lets it build", () => {
    preflight.current = { data: { ok: true, checks: [] } };
    renderDialog(vi.fn(), { ...AGENT, source: "phone", observeProject: null });

    expect(screen.queryByTestId("agent-project-note")).toBeNull();
    expect(buildButton()).toBeEnabled();
  });

  it("checks the version it builds from", () => {
    preflight.current = { data: { ok: true, checks: [] } };
    renderDialog();

    expect(mockPreflightArgs).toHaveBeenLastCalledWith("a1", "v1", {
      enabled: true,
    });
  });

  it("points a managed agent to the environment that holds its keys", async () => {
    preflight.current = rejected();
    agentDetail.current = {
      managedByEnvironment: true,
      managedBy: { id: "env-7", name: "Refunds env" },
    };
    renderDialog();

    const note = await screen.findByTestId("build-env-managed-keys");
    expect(note).toHaveTextContent(`The provider rejected ${KEY}`);
    expect(
      within(note).getByRole("link", { name: "Open Refunds env" }),
    ).toHaveAttribute("href", expect.stringContaining("env-7"));
    expect(screen.queryByTestId("agent-keys-form")).toBeNull();
    expect(buildButton()).toBeDisabled();
  });

  it("hides the keys form while agent detail is loading, then shows the form or managed alert once resolved", () => {
    preflight.current = rejected();
    agentDetail.current = undefined;
    agentDetail.isLoading = true;
    const client = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
    const dialog = () => (
      <QueryClientProvider client={client}>
        <BuildEnvironmentDialog agent={AGENT} open onClose={vi.fn()} />
      </QueryClientProvider>
    );
    const { rerender } = render(dialog());

    expect(screen.queryByTestId("agent-keys-form")).toBeNull();
    expect(screen.queryByTestId("build-env-managed-keys")).toBeNull();

    agentDetail.isLoading = false;
    agentDetail.current = { managedByEnvironment: false, managedBy: null };
    rerender(dialog());

    expect(screen.getByTestId("agent-keys-form")).toBeInTheDocument();
    expect(screen.queryByTestId("build-env-managed-keys")).toBeNull();

    agentDetail.isLoading = true;
    agentDetail.current = undefined;
    rerender(dialog());

    expect(screen.queryByTestId("agent-keys-form")).toBeNull();
    expect(screen.queryByTestId("build-env-managed-keys")).toBeNull();

    agentDetail.isLoading = false;
    agentDetail.current = {
      managedByEnvironment: true,
      managedBy: { id: "env-7", name: "Refunds env" },
    };
    rerender(dialog());

    expect(screen.queryByTestId("agent-keys-form")).toBeNull();
    expect(screen.getByTestId("build-env-managed-keys")).toBeInTheDocument();
  });

  it("keeps the form while the new version is checked, then builds from it", () => {
    const refetch = vi.fn();
    preflight.current = rejected(refetch);
    const client = new QueryClient();
    const dialog = () => (
      <QueryClientProvider client={client}>
        <BuildEnvironmentDialog agent={AGENT} open onClose={vi.fn()} />
      </QueryClientProvider>
    );
    const { rerender } = render(dialog());

    fireEvent.change(screen.getByLabelText(KEY), {
      target: { value: "sk-new" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Save to the agent and continue" }),
    );
    expect(mockChangeVersion).toHaveBeenCalledWith(
      { kind: "credentials", secret_values: { [KEY]: "sk-new" } },
      expect.any(Object),
    );

    act(() =>
      mockChangeVersion.mock.calls[0][1].onSuccess({ version: { id: "v2" } }),
    );
    rerender(dialog());
    expect(screen.getByTestId("agent-keys-form")).toBeInTheDocument();
    expect(
      screen.getByText("Saved as a new version. Checking it…"),
    ).toBeInTheDocument();
    expect(buildButton()).toBeDisabled();

    savedVersions.v2 = { id: "v2", label: "v2", check: "passed" };
    rerender(dialog());
    preflight.current = { data: { ok: true, checks: [] }, refetch };
    rerender(dialog());

    expect(screen.queryByTestId("agent-keys-form")).toBeNull();
    expect(refetch).toHaveBeenCalled();
    expect(mockPreflightArgs).toHaveBeenLastCalledWith("a1", "v2", {
      enabled: true,
    });
  });

  const olderVersion = () => {
    pickedVersions.current = [
      {
        id: "v0",
        version_number: 0,
        version_name_display: "v0",
        is_active: false,
        preflight_status: "passed",
        source: { kind: "github", repository: "acme/agent" },
      },
    ];
  };

  const pickVersion = (label) => {
    fireEvent.mouseDown(screen.getByRole("combobox"));
    fireEvent.click(screen.getByRole("option", { name: new RegExp(label) }));
  };

  it("lets an older version with working keys build while production's key is rejected", async () => {
    olderVersion();
    preflight.current = rejected();
    preflight.byVersion = { v0: { data: { ok: true, checks: [] } } };
    renderDialog();
    expect(await screen.findByTestId("agent-keys-form")).toBeInTheDocument();
    expect(buildButton()).toBeDisabled();

    pickVersion("v0");

    expect(screen.queryByTestId("agent-keys-form")).toBeNull();
    expect(buildButton()).toBeEnabled();
  });

  it("asks for keys again when production is picked back", async () => {
    olderVersion();
    preflight.current = rejected();
    preflight.byVersion = { v0: { data: { ok: true, checks: [] } } };
    renderDialog();
    pickVersion("v0");

    pickVersion("v1");

    expect(await screen.findByTestId("agent-keys-form")).toBeInTheDocument();
  });

  it("holds a build-time refusal against the version it was refused for", async () => {
    olderVersion();
    preflight.current = { data: { ok: true, checks: [] } };
    mockCreateJob.mockRejectedValue({
      error: "agent_preflight_failed",
      preflight_report: { missing: [], invalid: [KEY], checks: [] },
      agent_definition_id: "a1",
    });
    renderDialog();
    fireEvent.click(buildButton());
    expect(await screen.findByTestId("agent-keys-form")).toBeInTheDocument();

    pickVersion("v0");

    expect(screen.queryByTestId("agent-keys-form")).toBeNull();
    expect(buildButton()).toBeEnabled();
  });

  it("says before saving that new keys go onto production when an older version is picked", async () => {
    olderVersion();
    preflight.current = { data: { ok: true, checks: [] } };
    preflight.byVersion = { v0: rejected() };
    renderDialog();

    pickVersion("v0");

    const form = await screen.findByTestId("agent-keys-form");
    expect(form).toHaveTextContent(
      "saved on production (v1) as a new version, and this build then uses that new version instead of v0",
    );
  });

  it("keeps the standard note when production is the version picked", async () => {
    preflight.current = rejected();
    renderDialog();

    const form = await screen.findByTestId("agent-keys-form");

    expect(form).toHaveTextContent(
      "They are saved to the agent as a new version",
    );
    expect(form).not.toHaveTextContent("saved on production");
  });

  it("asks for new keys when the build itself finds them rejected", async () => {
    preflight.current = { data: { ok: true, checks: [] } };
    mintKey.mockReturnValueOnce("key-open").mockReturnValueOnce("key-fresh");
    mockCreateJob.mockRejectedValue({
      error: "agent_preflight_failed",
      preflight_report: { missing: [], invalid: [KEY], checks: [] },
      agent_definition_id: "a1",
    });
    renderDialog();

    fireEvent.click(buildButton());

    expect(await screen.findByTestId("agent-keys-form")).toBeInTheDocument();
    expect(
      within(screen.getByRole("dialog")).queryByText(/agent_preflight/),
    ).toBeNull();
    expect(buildButton()).toBeDisabled();
    expect(mintKey).toHaveBeenCalledTimes(2);
  });

  it("reads the build's rejected keys and says why Build is off", async () => {
    preflight.current = { data: { ok: true, checks: [] } };
    mockCreateJob.mockRejectedValue({
      error: "agent_preflight_failed",
      preflight_report: { missing: [], rejected: [KEY], checks: [] },
      agent_definition_id: "a1",
    });
    renderDialog();

    fireEvent.click(buildButton());

    const form = await screen.findByTestId("agent-keys-form");
    expect(within(form).getByLabelText(KEY)).toBeInTheDocument();
    expect(buildButton()).toBeDisabled();
    await expectSubmitTooltip("Replace the rejected keys first");
  });

  const refusedAtBuild = {
    error: "agent_preflight_failed",
    preflight_report: { missing: [], invalid: [KEY], checks: [] },
    agent_definition_id: "a1",
  };

  const saveNewKey = async () => {
    const form = await screen.findByTestId("agent-keys-form");
    fireEvent.change(within(form).getByLabelText(KEY), {
      target: { value: "sk-new" },
    });
    fireEvent.click(
      within(form).getByRole("button", {
        name: "Save to the agent and continue",
      }),
    );
    await act(async () =>
      mockChangeVersion.mock.calls[0][1].onSuccess({ version: { id: "v2" } }),
    );
  };

  it("sends the build again on the saved version once keys refused at build are replaced", async () => {
    preflight.current = { data: { ok: true, checks: [] } };
    mintKey
      .mockReturnValueOnce("key-open")
      .mockReturnValueOnce("key-refused")
      .mockReturnValueOnce("key-saved");
    mockCreateJob
      .mockRejectedValueOnce(refusedAtBuild)
      .mockResolvedValueOnce({ job: { job_id: "job-held" } });
    const onClose = renderDialog();
    fireEvent.click(buildButton());

    await saveNewKey();

    await waitFor(() => expect(mockCreateJob).toHaveBeenCalledTimes(2));
    const [first, firstKey] = mockCreateJob.mock.calls[0];
    const [again, againKey] = mockCreateJob.mock.calls[1];
    expect(again.metadata).toEqual({
      ...first.metadata,
      agent_version_id: "v2",
    });
    expect(again.scenario_count).toBe(first.scenario_count);
    expect(again.source).toEqual(first.source);
    expect(first).not.toHaveProperty("hold_until_checked");
    expect(again.hold_until_checked).toBe(true);
    expect(againKey).not.toBe(firstKey);
    expect(againKey).toBe("key-saved");
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(mockNavigate.mock.calls[0][0]).toContain("job-held");
  });

  it("shows why the build on the saved version was refused and stays open", async () => {
    preflight.current = { data: { ok: true, checks: [] } };
    mockCreateJob.mockRejectedValueOnce(refusedAtBuild).mockRejectedValueOnce({
      error: "version_not_ready",
      message:
        "This version is still being checked; wait a moment and try again.",
    });
    const onClose = renderDialog();
    fireEvent.click(buildButton());

    await saveNewKey();

    expect(
      await within(screen.getByRole("dialog")).findByRole("alert"),
    ).toHaveTextContent("This version is still being checked");
    expect(mockCreateJob).toHaveBeenCalledTimes(2);
    expect(mockNavigate).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
    expect(mockPreflightArgs).toHaveBeenLastCalledWith("a1", "v2", {
      enabled: true,
    });
  });

  it("sends no build when values the preflight only warned of are saved", async () => {
    preflight.current = {
      data: {
        ok: true,
        missing: [KEY],
        checks: [
          {
            name: "values",
            status: "warning",
            message: `This version has no value for ${KEY}`,
          },
        ],
      },
      refetch: vi.fn(),
    };
    const onClose = renderDialog();

    await saveNewKey();

    expect(mockCreateJob).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("keeps Build disabled for a viewer with permission wording when preflight is ok", async () => {
    auth.role = "Viewer";
    preflight.current = { data: { ok: true, checks: [] } };
    renderDialog();

    expect(buildButton()).toBeDisabled();
    fireEvent.click(buildButton());
    expect(mockCreateJob).not.toHaveBeenCalled();
    expect(screen.queryByTestId("agent-keys-form")).toBeNull();
    await expectSubmitTooltip(
      "You don't have permission to build an environment.",
    );
  });

  it("says to replace the stored rejected keys rather than fix the preflight", async () => {
    preflight.current = rejected();
    renderDialog();

    await screen.findByTestId("agent-keys-form");
    expect(buildButton()).toBeDisabled();
    await expectSubmitTooltip("Replace the rejected keys first");
  });

  it("asks a viewer to get an editor for the stored rejected keys", async () => {
    auth.role = "Viewer";
    preflight.current = rejected();
    renderDialog();

    await screen.findByText(
      `The provider rejected ${KEY}. Ask an editor to fix this.`,
    );
    expect(buildButton()).toBeDisabled();
    await expectSubmitTooltip("Ask an editor to replace the rejected keys");
  });

  it("does not offer a viewer the agent keys form", async () => {
    auth.role = "Viewer";
    preflight.current = rejected();
    renderDialog();

    expect(
      await screen.findByText(
        `The provider rejected ${KEY}. Ask an editor to fix this.`,
      ),
    ).toBeVisible();
    expect(screen.queryByTestId("agent-keys-form")).toBeNull();
  });

  it("enables building when unlinked, places the optional project note below preflight, and resolves the real server-assigned project after inline create", async () => {
    preflight.current = {
      data: {
        ok: true,
        checks: [{ name: "version", status: "ok", message: "v1 is ready" }],
      },
    };
    mockFetchDetailRaw.mockResolvedValue({
      id: "a1",
      agent_name: "Support",
      observe_project: {
        id: "11111111-2222-3333-4444-555555555555",
        name: "support-2",
        has_traces: false,
      },
    });
    const unlinked = { ...AGENT, observeProject: null };
    renderDialog(vi.fn(), unlinked);

    expect(buildButton()).toBeEnabled();

    const preflightCard = screen.getByTestId("build-env-preflight");
    const note = screen.getByTestId("agent-project-note");
    expect(
      preflightCard.compareDocumentPosition(note) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(note).toHaveTextContent("Support has no tracing project");
    expect(note).toHaveTextContent("You can still build without one.");

    fireEvent.click(screen.getByRole("button", { name: "Create support" }));
    expect(mockLinkMutate).toHaveBeenCalledWith(
      { reserveProject: true, projectName: "support" },
      expect.any(Object),
    );
    await act(async () => {
      // Backend PUT /edit/ returns { message, agent } without observe_project.
      await mockLinkMutate.mock.calls[0][1].onSuccess({
        data: { message: "ok", agent: { id: "a1" } },
      });
    });

    expect(mockFetchDetailRaw).toHaveBeenCalledWith("a1");
    expect(buildButton()).toBeEnabled();
    expect(screen.getByTestId("agent-project-linked")).toHaveTextContent(
      "Traces go to support-2",
    );
  });

  it("submits a build when the agent has no tracing project", async () => {
    preflight.current = { data: { ok: true, checks: [] } };
    mockCreateJob.mockResolvedValue({ job: { job_id: "job-unlinked" } });
    const onClose = renderDialog(vi.fn(), { ...AGENT, observeProject: null });

    expect(buildButton()).toBeEnabled();
    fireEvent.click(buildButton());

    await waitFor(() => expect(mockCreateJob).toHaveBeenCalledTimes(1));
    expect(mockNavigate.mock.calls[0][0]).toContain("job-unlinked");
    expect(onClose).toHaveBeenCalled();
  });

  it("fails closed on write controls when auth role is undefined or viewer", () => {
    auth.role = undefined;
    preflight.current = { data: { ok: true, checks: [] } };
    renderDialog(vi.fn(), { ...AGENT, observeProject: null });
    expect(
      screen.getByRole("button", { name: "Create support" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Pick existing" }),
    ).toBeDisabled();
    expect(buildButton()).toBeDisabled();
  });

  it("offers an optional observability switch for linked hosted Vapi/Retell agents with observability off", () => {
    preflight.current = { data: { ok: true, checks: [] } };
    const hostedOff = {
      ...AGENT,
      source: "vapi",
      provider: "vapi",
      observabilityEnabled: false,
      observeProject: { id: "p-vapi", name: "support-calls" },
    };
    renderDialog(vi.fn(), hostedOff);

    expect(buildButton()).toBeEnabled();
    const note = screen.getByTestId("agent-project-pull");
    expect(note).toHaveTextContent("Pull its Vapi calls into support-calls");

    fireEvent.click(within(note).getByRole("checkbox"));
    expect(mockObsMutate).toHaveBeenCalledWith(
      { enabled: true },
      expect.any(Object),
    );
  });

  it("suppresses the contradictory '0 credential names' Verified row when a values warning is present", () => {
    preflight.current = {
      data: {
        ok: true,
        missing: [KEY],
        checks: [
          {
            name: "credentials",
            status: "ok",
            message: "0 credential names come from the version",
          },
          WARNING,
        ],
      },
    };
    renderDialog();

    const card = screen.getByTestId("build-env-preflight");
    expect(card).toHaveTextContent(WARNING.message);
    expect(card).toHaveTextContent("Warning");
    expect(card).not.toHaveTextContent(
      "0 credential names come from the version",
    );
    expect(card).not.toHaveTextContent("Verified");
  });

  it("lists a pending version as disabled beside the ready ones", () => {
    versionsPage.results = [
      {
        id: "v2",
        version_number: 2,
        version_name_display: "v2",
        is_active: false,
        preflight_status: "pending",
        check_step: "reading",
        source: { kind: "github", repository: "acme/agent" },
      },
      {
        id: "v1",
        version_number: 1,
        version_name_display: "v1",
        is_active: true,
        preflight_status: "passed",
        source: { kind: "github", repository: "acme/agent" },
      },
    ];
    renderDialog();

    fireEvent.mouseDown(screen.getByRole("combobox"));
    const pending = screen.getByTestId("build-env-version-pending");
    expect(pending).toHaveTextContent("v2being read");
    expect(pending).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByRole("option", { name: /v1/ })).toBeInTheDocument();
  });

  it("lists every pending version when none is ready", () => {
    const pendingVersion = (id, n) => ({
      id,
      version_number: n,
      version_name_display: id,
      is_active: false,
      preflight_status: "pending",
      check_step: "reading",
      source: { kind: "github", repository: "acme/agent" },
    });
    versionsPage.results = [pendingVersion("v2", 2), pendingVersion("v1", 1)];
    renderDialog(vi.fn(), { ...AGENT, activeVersionId: null });

    expect(screen.getByRole("combobox")).toHaveTextContent("v2 being read");
    fireEvent.mouseDown(screen.getByRole("combobox"));
    const rows = screen.getAllByTestId("build-env-version-pending");
    expect(rows).toHaveLength(2);
    rows.forEach((row) => expect(row).toHaveAttribute("aria-disabled", "true"));
    expect(rows[0]).toHaveTextContent("v2being read");
    expect(rows[1]).toHaveTextContent("v1being read");
  });

  it("says no version is ready when the only version failed", () => {
    versionsPage.results = [
      {
        id: "v1",
        version_number: 1,
        version_name_display: "v1",
        is_active: false,
        preflight_status: "failed",
        source: { kind: "github", repository: "acme/agent" },
      },
    ];
    renderDialog(vi.fn(), { ...AGENT, activeVersionId: null });

    expect(screen.getByRole("combobox")).toHaveTextContent(
      "No ready version yet",
    );
  });

  it("does not list the chosen pending version twice", () => {
    versionsPage.results = [
      {
        id: "v2",
        version_number: 2,
        version_name_display: "v2",
        is_active: false,
        preflight_status: "pending",
        check_step: "reading",
        source: { kind: "github", repository: "acme/agent" },
      },
      {
        id: "v1",
        version_number: 1,
        version_name_display: "v1",
        is_active: true,
        preflight_status: "passed",
        source: { kind: "github", repository: "acme/agent" },
      },
    ];
    savedVersions.v2 = {
      id: "v2",
      label: "v2",
      isActive: false,
      check: "pending",
      source: { kind: "github" },
    };
    pickedVersions.current = [];
    renderDialog(vi.fn(), { ...AGENT, activeVersionId: "v2" });

    fireEvent.mouseDown(screen.getByRole("combobox"));
    expect(screen.getAllByRole("option", { name: /v2/ })).toHaveLength(1);
  });

  it("names the version being read instead of a blank combobox, and Re-run refetches both preflight and versions", () => {
    const preflightRefetch = vi.fn();
    versionsPage.results = [
      {
        id: "v1",
        version_number: 1,
        version_name_display: "v1",
        is_active: false,
        preflight_status: "pending",
        source: { kind: "github", repository: "acme/agent" },
      },
    ];
    preflight.current = {
      data: {
        ok: false,
        checks: [
          { name: "version", status: "failed", message: "v1 is still reading" },
        ],
      },
      isFetching: false,
      refetch: preflightRefetch,
    };

    const client = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
    const ui = () => (
      <QueryClientProvider client={client}>
        <BuildEnvironmentDialog
          agent={{ ...AGENT, activeVersionId: null }}
          open
          onClose={vi.fn()}
        />
      </QueryClientProvider>
    );
    const { rerender } = render(ui());

    expect(screen.getByRole("combobox")).toHaveTextContent("v1 being checked");
    const rerunBtn = within(
      screen.getByTestId("build-env-preflight"),
    ).getByRole("button", { name: "Re-run" });
    expect(rerunBtn).toBeEnabled();

    fireEvent.click(rerunBtn);
    expect(preflightRefetch).toHaveBeenCalledTimes(1);
    expect(versionsPage.refetch).toHaveBeenCalledTimes(1);

    versionsPage.isFetching = true;
    rerender(ui());
    expect(
      within(screen.getByTestId("build-env-preflight")).getByRole("button", {
        name: "Re-run",
      }),
    ).toBeDisabled();
  });

  describe("refetching the preflight when a version's check settles", () => {
    const withCheck = (status) => {
      versionsPage.results = [
        {
          id: "v1",
          version_number: 1,
          version_name_display: "v1",
          is_active: true,
          preflight_status: status,
          source: { kind: "github", repository: "acme/agent" },
        },
      ];
      savedVersions["v1"] = {
        id: "v1",
        label: "v1",
        isActive: true,
        check: status,
      };
    };

    const mountWith = (status) => {
      const refetch = vi.fn();
      preflight.current = { data: { ok: true, checks: [] }, refetch };
      withCheck(status);
      const client = new QueryClient();
      const ui = () => (
        <QueryClientProvider client={client}>
          <BuildEnvironmentDialog agent={AGENT} open onClose={vi.fn()} />
        </QueryClientProvider>
      );
      const view = render(ui());
      return { refetch, rerender: () => view.rerender(ui()) };
    };

    it("refetches once when the check goes from pending to passed", () => {
      const { refetch, rerender } = mountWith("pending");
      expect(refetch).not.toHaveBeenCalled();

      withCheck("passed");
      rerender();
      expect(refetch).toHaveBeenCalledTimes(1);

      rerender();
      expect(refetch).toHaveBeenCalledTimes(1);
    });

    it("does not refetch when the check was never pending", () => {
      const { refetch, rerender } = mountWith("passed");

      withCheck("failed");
      rerender();
      rerender();
      expect(refetch).not.toHaveBeenCalled();
    });
  });

  it("reads the versions anew where another page read one as being checked", () => {
    // It may have passed on the way here, and the event that said so is gone.
    renderDialog();
    const cached = (status) => ({
      state: { data: { pages: [{ results: [{ preflight_status: status }] }] } },
    });
    const { refetchOnMount } = versionsPage.asked;
    expect(refetchOnMount(cached("pending"))).toBe("always");
    expect(refetchOnMount(cached("passed"))).toBe(true);
  });

  it("disables Build environment with a reading explanation when the agent is still being read", async () => {
    versionsPage.results = [
      {
        id: "v1",
        version_number: 1,
        version_name_display: "v1",
        is_active: false,
        preflight_status: "pending",
        check_step: "reading",
        source: { kind: "github", repository: "acme/agent" },
      },
    ];
    savedVersions["v1"] = {
      id: "v1",
      label: "v1",
      check: "pending",
      checkStep: "reading",
    };
    preflight.current = {
      data: {
        ok: false,
        version_id: "v1",
        checks: [
          {
            name: "version",
            status: "in_progress",
            message:
              "v1 is still checking. Wait for the check to pass before building.",
          },
          {
            name: "found_check",
            status: "pending",
            message: "check what we found about this agent first",
          },
        ],
      },
    };
    renderDialog({ ...AGENT, activeVersionId: null });

    expect(buildButton()).toBeDisabled();
    expect(screen.getByTestId("build-env-preflight")).toHaveTextContent(
      "v1 is still being read. This updates on its own.",
    );
    await expectSubmitTooltip(
      "This agent is still being read. Wait for reading to finish first.",
    );
  });

  describe("the version a build uses", () => {
    const NO_PROMPT =
      "Version v1 has no prompt (target_system_prompt), which a LiveKit agent needs to be built. Pick a version that has one, or make the version that has one production, then build again.";
    const missing = (name, message) => ({
      data: {
        ok: false,
        checks: [
          { name: "version", status: "ok", message: "v1 is ready" },
          { name, status: "blocked", message },
        ],
      },
    });

    it("names the production version it builds from", () => {
      preflight.current = { data: { ok: true, checks: [] } };
      renderDialog();

      expect(screen.getByTestId("build-env-version-used")).toHaveTextContent(
        "This build uses v1, the production version.",
      );
    });

    it("says when the picked version is not production", () => {
      olderVersion();
      preflight.current = { data: { ok: true, checks: [] } };
      renderDialog();

      pickVersion("v0");

      expect(screen.getByTestId("build-env-version-used")).toHaveTextContent(
        "This build uses v0, which is not the production version (v1 is).",
      );
    });

    it("warns about a version with no prompt and won't build until another is picked", async () => {
      olderVersion();
      preflight.current = missing("agent_prompt_missing", NO_PROMPT);
      preflight.byVersion = { v0: { data: { ok: true, checks: [] } } };
      renderDialog();

      expect(screen.getByTestId("build-env-version-warning")).toHaveTextContent(
        NO_PROMPT,
      );
      // Said once: the preflight card leaves that check to the warning.
      const card = screen.getByTestId("build-env-preflight");
      expect(within(card).queryByText(NO_PROMPT)).toBeNull();
      expect(within(card).getByText("v1 is ready")).toBeInTheDocument();
      expect(screen.getAllByText(NO_PROMPT)).toHaveLength(1);
      expect(buildButton()).toBeDisabled();
      await expectSubmitTooltip("Pick a version that has a prompt");

      pickVersion("v0");

      expect(screen.queryByTestId("build-env-version-warning")).toBeNull();
      expect(buildButton()).toBeEnabled();
    });

    it("warns about a LiveKit version with no dispatch name", async () => {
      const message =
        "Version v1 has no LiveKit dispatch agent name (agent_name), which a LiveKit agent needs to be built. Pick a version that has one, or make the version that has one production, then build again.";
      preflight.current = missing("livekit_agent_name_missing", message);
      renderDialog();

      expect(screen.getByTestId("build-env-version-warning")).toHaveTextContent(
        message,
      );
      expect(buildButton()).toBeDisabled();
      await expectSubmitTooltip(
        "Pick a version that has a dispatch agent name",
      );
    });

    it("warns about a version whose prompt is past the limit", async () => {
      const message =
        "Version v1 can't be built: target_system_prompt is required to be at most 65536 characters.";
      preflight.current = missing("agent_prompt_too_long", message);
      renderDialog();

      expect(screen.getByTestId("build-env-version-warning")).toHaveTextContent(
        message,
      );
      expect(screen.getAllByText(message)).toHaveLength(1);
      expect(buildButton()).toBeDisabled();
      await expectSubmitTooltip(
        "Pick a version whose prompt is within 65,536 characters",
      );
    });
  });

  it("invalidates both Agent Tab and My Environments caches after creating a build", async () => {
    preflight.current = { data: { ok: true, checks: [] } };
    mockCreateJob.mockResolvedValueOnce({ job: { job_id: "job-new-1" } });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const keys = [
      ["agents", "detail", "a1"],
      ["agents", "environments", "a1"],
      ["agents", "connected"],
      ["agent-definition-versions", "a1"],
      ["simulate-environments", "list", { page: 1, limit: 25 }],
    ];
    keys.forEach((key) => client.setQueryData(key, { cached: true }));

    render(
      <QueryClientProvider client={client}>
        <BuildEnvironmentDialog agent={AGENT} open onClose={vi.fn()} />
      </QueryClientProvider>,
    );

    fireEvent.click(buildButton());

    await waitFor(() =>
      expect(mockNavigate).toHaveBeenCalledWith(
        expect.stringContaining("job-new-1"),
      ),
    );
    keys.forEach((key) =>
      expect(client.getQueryState(key)?.isInvalidated).toBe(true),
    );
  });
});

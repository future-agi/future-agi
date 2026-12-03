import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import BuildEnvironmentDialog from "../BuildEnvironmentDialog";

const mockNavigate = vi.fn();
const mockSnackbar = vi.fn();
const mockCreateJob = vi.fn();
const preflight = { current: {} };
const versionsPage = { hasNextPage: false, fetchNextPage: vi.fn() };

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mockNavigate,
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  useSnackbar: () => ({ enqueueSnackbar: mockSnackbar }),
}));

vi.mock("src/api/agent-definition/agent-definition-version", () => ({
  useAgentDefinitionVersions: () => ({
    data: {
      pages: [
        {
          results: [
            {
              id: "v1",
              version_number: 1,
              version_name_display: "v1",
              is_active: true,
              preflight_status: "passed",
              source: { kind: "github", repository: "acme/agent" },
            },
          ],
        },
      ],
    },
    hasNextPage: versionsPage.hasNextPage,
    isFetchingNextPage: false,
    fetchNextPage: versionsPage.fetchNextPage,
  }),
}));

const agentDetail = { current: { managedByEnvironment: false } };
const savedVersions = {};
const mockChangeVersion = vi.fn();
const mockPreflightArgs = vi.fn();
vi.mock("src/api/agents/agentDetail", async (importOriginal) => ({
  ...(await importOriginal()),
  useAgentVersion: (agentId, versionId) => ({
    data: savedVersions[versionId],
  }),
  useAgentDetail: () => ({ data: agentDetail.current }),
  useChangeVersion: () => ({ mutate: mockChangeVersion, isPending: false }),
  useBuildPreflight: (...args) => {
    mockPreflightArgs(...args);
    return preflight.current;
  },
}));

const mintKey = vi.fn(() => "key-1");
vi.mock("src/api/harness/harness", () => ({
  createHarnessJob: (...args) => mockCreateJob(...args),
  harnessIdempotencyKey: () => mintKey(),
}));

const AGENT = { id: "a1", name: "Support", activeVersionId: "v1" };

const renderDialog = (onClose = vi.fn()) => {
  render(<BuildEnvironmentDialog agent={AGENT} open onClose={onClose} />);
  return onClose;
};

const buildButton = () =>
  screen.getByRole("button", { name: "Build environment" });

beforeEach(() => {
  versionsPage.hasNextPage = false;
  versionsPage.fetchNextPage = vi.fn();
  mockNavigate.mockReset();
  mockSnackbar.mockReset();
  mockCreateJob.mockReset();
  mockChangeVersion.mockReset();
  mockPreflightArgs.mockReset();
  mintKey.mockClear();
  agentDetail.current = { managedByEnvironment: false };
  for (const id of Object.keys(savedVersions)) delete savedVersions[id];
});

describe("BuildEnvironmentDialog", () => {
  it("won't build when the preflight finds a problem", () => {
    preflight.current = {
      data: {
        ok: false,
        checks: [
          { name: "code", status: "failed", message: "No code is stored" },
        ],
      },
    };
    renderDialog();
    expect(screen.getByText("No code is stored")).toBeInTheDocument();
    expect(screen.getByTestId("build-env-reason")).toHaveTextContent(
      "Fix what the preflight found first",
    );
    expect(buildButton()).toBeDisabled();
  });

  it("shows why the preflight failed and retries it", () => {
    const refetch = vi.fn();
    preflight.current = {
      isError: true,
      error: { response: { data: { detail: "GitHub is not reachable" } } },
      refetch,
    };
    renderDialog();
    expect(screen.getByTestId("build-env-reason")).toHaveTextContent(
      "GitHub is not reachable",
    );
    expect(buildButton()).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it("builds from the chosen version and opens the new environment", async () => {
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
    fireEvent.click(buildButton());

    await waitFor(() => expect(mockNavigate).toHaveBeenCalledTimes(1));
    const [payload, key] = mockCreateJob.mock.calls[0];
    expect(payload.test_focus).toBe("Check refund eligibility.");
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

    expect(screen.getByText(WARNING.message)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Build environment" }),
    ).toBeNull();
    expect(screen.queryByTestId("build-env-reason")).toBeNull();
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

  it("keeps the plain label with nothing to warn of", () => {
    preflight.current = {
      data: {
        ok: true,
        checks: [{ name: "version", status: "ok", message: "v1 is ready" }],
      },
    };
    renderDialog();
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

  it("asks for new keys when the provider rejects the stored ones", () => {
    preflight.current = rejected();
    renderDialog();

    const form = screen.getByTestId("agent-keys-form");
    expect(within(form).getByLabelText(KEY)).toBeInTheDocument();
    expect(screen.queryByTestId("build-env-managed-keys")).toBeNull();
    expect(buildButton()).toBeDisabled();
  });

  it("checks the version it builds from", () => {
    preflight.current = { data: { ok: true, checks: [] } };
    renderDialog();

    expect(mockPreflightArgs).toHaveBeenLastCalledWith("a1", "v1", {
      enabled: true,
    });
  });

  it("points a managed agent to the environment that holds its keys", () => {
    preflight.current = rejected();
    agentDetail.current = {
      managedByEnvironment: true,
      managedBy: { id: "env-7", name: "Refunds env" },
    };
    renderDialog();

    const note = screen.getByTestId("build-env-managed-keys");
    expect(note).toHaveTextContent(`The provider rejected ${KEY}`);
    expect(
      within(note).getByRole("link", { name: "Open Refunds env" }),
    ).toHaveAttribute("href", expect.stringContaining("env-7"));
    expect(screen.queryByTestId("agent-keys-form")).toBeNull();
    expect(buildButton()).toBeDisabled();
  });

  it("keeps the form while the new version is checked, then builds from it", () => {
    const refetch = vi.fn();
    preflight.current = rejected(refetch);
    const { rerender } = render(
      <BuildEnvironmentDialog agent={AGENT} open onClose={vi.fn()} />,
    );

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

    preflight.current = { data: { ok: true, checks: [] }, refetch };
    act(() =>
      mockChangeVersion.mock.calls[0][1].onSuccess({ version: { id: "v2" } }),
    );
    rerender(<BuildEnvironmentDialog agent={AGENT} open onClose={vi.fn()} />);
    expect(
      screen.getByText("Saved as a new version. Checking it…"),
    ).toBeInTheDocument();
    expect(buildButton()).toBeDisabled();

    savedVersions.v2 = { id: "v2", label: "v2", check: "passed" };
    rerender(<BuildEnvironmentDialog agent={AGENT} open onClose={vi.fn()} />);

    expect(screen.queryByTestId("agent-keys-form")).toBeNull();
    expect(refetch).toHaveBeenCalled();
    expect(mockPreflightArgs).toHaveBeenLastCalledWith("a1", "v2", {
      enabled: true,
    });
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
});

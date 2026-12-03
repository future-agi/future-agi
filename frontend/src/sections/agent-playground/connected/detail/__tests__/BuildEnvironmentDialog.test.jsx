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

vi.mock("src/api/agents/agentDetail", async (importOriginal) => ({
  ...(await importOriginal()),
  useAgentVersion: () => ({ data: undefined }),
  useBuildPreflight: () => preflight.current,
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
  mintKey.mockClear();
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
});

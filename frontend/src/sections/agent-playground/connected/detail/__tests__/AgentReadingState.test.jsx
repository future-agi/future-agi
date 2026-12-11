import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, fireEvent, render, screen, within } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { agentDetailQueryKey } from "src/api/agents/agentDetail";
import AgentReadingState from "../AgentReadingState";

const state = { list: { data: { pages: [{ results: [] }] } } };
const auth = { role: "Owner" };
const changeMutate = vi.fn();
const retryMutate = vi.fn();
const snackbar = vi.fn();

vi.mock("src/api/agent-definition/agent-definition-version", () => ({
  useAgentDefinitionVersions: () => state.list,
}));
vi.mock("src/api/agents/agentDetail", async () => ({
  ...(await vi.importActual("src/api/agents/agentDetail")),
  useChangeVersion: () => ({ mutate: changeMutate, isPending: false }),
  useRetryVersion: () => ({ mutate: retryMutate, isPending: false }),
}));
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
vi.mock("src/api/agents/agentConnect", () => ({
  useFoundCheck: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => auth,
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  useSnackbar: () => ({ enqueueSnackbar: snackbar }),
}));

const agent = { id: "agent-1", foundCheck: { required: false, doneAt: null } };
const FILE = "GOOGLE_APPLICATION_CREDENTIALS_JSON";

const version = (preflight_status) => ({
  id: "v1",
  version_number: 1,
  version_name_display: "v1",
  preflight_status,
  check_step: preflight_status === "pending" ? "reading" : null,
});

const show = (client) =>
  render(
    <QueryClientProvider client={client}>
      <AgentReadingState agent={agent} />
    </QueryClientProvider>,
  );

const listOf = (...rows) => ({ data: { pages: [{ results: rows }] } });

const hoursAgo = (hours) =>
  new Date(Date.now() - hours * 3600 * 1000).toISOString();

const credentialsMissing = {
  ...version("failed"),
  check_failure: {
    code: "credentials_missing",
    message: "Missing credentials: ANTHROPIC_API_KEY, SEARCH_TOKEN",
    retryable: false,
    missing: ["ANTHROPIC_API_KEY", "SEARCH_TOKEN"],
  },
};

beforeEach(() => {
  auth.role = "Owner";
  changeMutate.mockReset();
  retryMutate.mockReset();
  snackbar.mockReset();
  state.list = { data: { pages: [{ results: [version("pending")] }] } };
});

describe("AgentReadingState", () => {
  it("refreshes the agent and its Definition tab once its reading finishes", () => {
    const client = new QueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    const view = show(client);
    expect(invalidate).not.toHaveBeenCalled();

    state.list = { data: { pages: [{ results: [version("passed")] }] } };
    view.rerender(
      <QueryClientProvider client={client}>
        <AgentReadingState agent={agent} />
      </QueryClientProvider>,
    );

    expect(invalidate).toHaveBeenCalledWith({
      queryKey: agentDetailQueryKey("agent-1"),
    });
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["agents", "version", "agent-1"],
    });
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["agents", "stored-agent", "agent-1"],
    });
  });

  it("leaves an agent whose version was already checked alone", () => {
    state.list = { data: { pages: [{ results: [version("passed")] }] } };
    const client = new QueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");

    show(client);

    expect(invalidate).not.toHaveBeenCalled();
  });

  it("offers Retry on a check pending past the server's wait limit", () => {
    state.list = listOf({ ...version("pending"), created_at: hoursAgo(2) });
    show(new QueryClient());

    expect(screen.getByTestId("agent-reading-state")).toHaveTextContent(
      "taking longer than it should",
    );
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(retryMutate).toHaveBeenCalledWith(
      { versionId: "v1" },
      expect.any(Object),
    );
  });

  it("dates a stalled check from its latest start, not its creation", () => {
    state.list = listOf({
      ...version("pending"),
      created_at: hoursAgo(3),
      check_started_at: hoursAgo(0.1),
    });
    show(new QueryClient());

    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("offers no Retry while a check is still within the wait limit", () => {
    state.list = listOf({ ...version("pending"), created_at: hoursAgo(0.5) });
    show(new QueryClient());

    expect(screen.getByTestId("agent-reading-state")).toHaveTextContent(
      "Reading v1",
    );
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("asks an editor for the credentials the first check found missing", () => {
    state.list = listOf(credentialsMissing);
    show(new QueryClient());

    expect(screen.getByTestId("agent-credentials-form")).toBeInTheDocument();
    expect(screen.getByLabelText("ANTHROPIC_API_KEY")).toHaveAttribute(
      "type",
      "password",
    );
    expect(screen.getByLabelText("SEARCH_TOKEN")).toHaveAttribute(
      "type",
      "password",
    );
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    const rows = within(screen.getByTestId("agent-keys-rows"));
    expect(rows.getAllByText("Missing")).toHaveLength(2);
    expect(rows.queryByRole("button", { name: "Save credentials" })).toBeNull();
  });

  it("asks an editor for new values for the keys the provider rejected", () => {
    state.list = listOf({
      ...version("failed"),
      check_failure: {
        code: "credentials_rejected",
        message: "Rejected by the provider: ANTHROPIC_API_KEY",
        retryable: false,
        invalid: ["ANTHROPIC_API_KEY"],
      },
    });
    show(new QueryClient());

    const form = within(screen.getByTestId("agent-credentials-form"));
    expect(form.getByText("Rejected by the provider")).toBeVisible();
    expect(
      form.getByText("The provider rejected the agent's keys"),
    ).toBeVisible();
    fireEvent.change(form.getByLabelText("ANTHROPIC_API_KEY"), {
      target: { value: "sk-new" },
    });
    fireEvent.click(form.getByRole("button", { name: "Save credentials" }));
    expect(changeMutate).toHaveBeenCalledWith(
      { kind: "credentials", secret_values: { ANTHROPIC_API_KEY: "sk-new" } },
      expect.any(Object),
    );
  });

  it("saves the missing credentials as a credentials change", () => {
    state.list = listOf(credentialsMissing);
    show(new QueryClient());
    const save = screen.getByRole("button", { name: "Save credentials" });

    fireEvent.change(screen.getByLabelText("ANTHROPIC_API_KEY"), {
      target: { value: "sk-ant-1" },
    });
    expect(save).toBeDisabled();
    fireEvent.change(screen.getByLabelText("SEARCH_TOKEN"), {
      target: { value: "tok-2" },
    });
    fireEvent.click(save);

    expect(changeMutate).toHaveBeenCalledWith(
      {
        kind: "credentials",
        secret_values: { ANTHROPIC_API_KEY: "sk-ant-1", SEARCH_TOKEN: "tok-2" },
      },
      expect.any(Object),
    );
    act(() =>
      changeMutate.mock.calls[0][1].onSuccess({
        version: { version_name_display: "v2" },
      }),
    );
    expect(snackbar).toHaveBeenCalledWith(
      "v2 created with these credentials and is being checked",
      { variant: "success" },
    );
  });

  it("asks for a missing credential file with an upload and saves it as a file", () => {
    state.list = listOf({
      ...version("failed"),
      check_failure: {
        code: "credentials_missing",
        message: `Missing credentials: ${FILE}, SEARCH_TOKEN`,
        retryable: false,
        missing: [FILE, "SEARCH_TOKEN"],
        files: [FILE],
      },
    });
    show(new QueryClient());
    const save = screen.getByRole("button", { name: "Save credentials" });

    expect(screen.queryByLabelText(FILE)).toBeNull();
    fireEvent.change(screen.getByLabelText("SEARCH_TOKEN"), {
      target: { value: "tok-2" },
    });
    expect(save).toBeDisabled();
    fireEvent.change(screen.getByLabelText(`Credential file for ${FILE}`), {
      target: { files: [new File(["{}"], "sa.json")] },
    });
    expect(screen.getByText("sa.json")).toBeVisible();
    fireEvent.click(save);

    expect(changeMutate).toHaveBeenCalledWith(
      {
        kind: "credentials",
        secret_values: { SEARCH_TOKEN: "tok-2" },
        files: ["ref-1"],
      },
      expect.any(Object),
    );
  });

  it("shows a read-only member the missing credentials without a form", () => {
    auth.role = "workspace_viewer";
    state.list = listOf(credentialsMissing);
    show(new QueryClient());

    expect(screen.getByTestId("agent-reading-state")).toHaveTextContent(
      "ANTHROPIC_API_KEY",
    );
    expect(screen.queryByTestId("agent-credentials-form")).toBeNull();
  });

  it("prefixes non-reading check failures with 'Check failed for' instead of 'Couldn't read'", () => {
    state.list = listOf({
      ...version("failed"),
      check_failure: {
        code: "provider_target_failed",
        message: "Couldn't reach this agent on the provider.",
        retryable: true,
      },
    });
    show(new QueryClient());

    expect(screen.getByTestId("agent-reading-state")).toHaveTextContent(
      "Check failed for v1: Couldn't reach this agent on the provider.",
    );
  });

  it("shows call counts and offers Retry read when v1 hits agent_reading_call_limit", () => {
    state.list = listOf({
      ...version("failed"),
      check_failure: {
        code: "agent_reading_call_limit",
        message:
          "We stopped reading this agent because it was taking too many steps.",
        retryable: false,
        calls: 61,
        limit: 60,
      },
    });
    show(new QueryClient());

    const banner = screen.getByTestId("agent-reading-state");
    expect(banner).toHaveTextContent("Couldn't read v1:");
    expect(banner).toHaveTextContent("(61/60 model calls)");
    fireEvent.click(screen.getByRole("button", { name: "Retry read" }));
    expect(retryMutate).toHaveBeenCalledWith(
      { versionId: "v1" },
      expect.any(Object),
    );
  });

  it("shows the Looks right banner only when foundCheck is required and v1 passed", () => {
    const needsCheck = {
      id: "agent-1",
      foundCheck: { required: true, doneAt: null },
    };
    state.list = listOf(version("passed"));
    const client = new QueryClient();
    const view = render(
      <QueryClientProvider client={client}>
        <AgentReadingState agent={needsCheck} />
      </QueryClientProvider>,
    );

    expect(screen.getByTestId("agent-found-check")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Looks right" }),
    ).toBeInTheDocument();

    for (const status of ["legacy", null]) {
      state.list = listOf(version(status));
      view.rerender(
        <QueryClientProvider client={client}>
          <AgentReadingState agent={needsCheck} />
        </QueryClientProvider>,
      );
      expect(screen.queryByTestId("agent-found-check")).toBeNull();
    }

    state.list = listOf(version("passed"));
    view.rerender(
      <QueryClientProvider client={client}>
        <AgentReadingState agent={agent} />
      </QueryClientProvider>,
    );
    expect(screen.queryByTestId("agent-found-check")).toBeNull();
  });
});

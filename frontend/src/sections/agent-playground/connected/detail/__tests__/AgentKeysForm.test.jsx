import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import AgentKeysForm from "../AgentKeysForm";

const saved = vi.hoisted(() => ({ current: {} }));
const refetch = vi.hoisted(() => vi.fn());
const change = vi.hoisted(() => vi.fn());
const pollArgs = vi.hoisted(() => vi.fn());

const uploaded = vi.hoisted(() => ({
  secret_ref: "ref-1",
  environment_name: "GOOGLE_APPLICATION_CREDENTIALS",
  name: "sa.json",
  size: 2,
}));

vi.mock(
  "src/api/simulate-environments/environments",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useUploadSecretFile: () => ({
      mutate: (_vars, { onSuccess }) => onSuccess(uploaded),
      isPending: false,
      isError: false,
    }),
  }),
);

vi.mock("src/api/agents/agentDetail", () => ({
  useAgentVersion: (...args) => {
    pollArgs(...args);
    return { ...saved.current, refetch };
  },
  useChangeVersion: () => ({ mutate: change, isPending: false }),
}));

const KEY = "OPENAI_API_KEY";
const FILE = "GOOGLE_APPLICATION_CREDENTIALS_JSON";
const rejectedRow = { name: KEY, reason: "rejected", kind: "value" };

const saveKey = (onReady = vi.fn()) => {
  render(<AgentKeysForm agentId="a1" rows={[rejectedRow]} onReady={onReady} />);
  fireEvent.change(screen.getByLabelText(KEY), { target: { value: "sk-new" } });
  fireEvent.click(
    screen.getByRole("button", { name: "Save to the agent and continue" }),
  );
  act(() => change.mock.calls[0][1].onSuccess({ version: { id: "v2" } }));
  return onReady;
};

describe("AgentKeysForm check", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    saved.current = {};
    refetch.mockReset();
    change.mockReset();
    pollArgs.mockReset();
  });

  it("shows the check while it is pending", () => {
    saved.current = {
      data: { id: "v2", label: "v2", check: "pending" },
    };
    saveKey();

    expect(
      screen.getByText("Saved as a new version. Checking it…"),
    ).toBeVisible();
    expect(screen.getByLabelText(KEY)).toBeDisabled();
  });

  it("stops waiting after the time limit and offers to check again", () => {
    saved.current = { data: { id: "v2", label: "v2", check: "pending" } };
    saveKey();

    act(() => {
      vi.advanceTimersByTime(3 * 60 * 1000);
    });

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Its check is taking longer than expected",
    );
    expect(screen.getByLabelText(KEY)).toBeEnabled();
    expect(pollArgs).toHaveBeenLastCalledWith("a1", "v2", { pollCheck: false });

    fireEvent.click(screen.getByRole("button", { name: "Check again" }));

    expect(refetch).toHaveBeenCalledTimes(1);
    expect(
      screen.getByText("Saved as a new version. Checking it…"),
    ).toBeVisible();
    expect(pollArgs).toHaveBeenLastCalledWith("a1", "v2", { pollCheck: true });
  });

  it("says so when the new version cannot be read, and retries the read", () => {
    saved.current = { data: undefined, isError: true };
    saveKey();

    expect(screen.getByRole("alert")).toHaveTextContent(
      "its check could not be read",
    );
    expect(screen.getByLabelText(KEY)).toBeEnabled();

    fireEvent.click(screen.getByRole("button", { name: "Check again" }));

    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it.each(["discarded", "legacy", null])(
    "does not leave a %s check silent",
    (check) => {
      saved.current = { data: { id: "v2", label: "v2", check } };
      saveKey();

      expect(screen.getByRole("alert")).toHaveTextContent(
        "v2 was saved, but its check did not finish",
      );
      expect(screen.getByLabelText(KEY)).toBeEnabled();
    },
  );

  it("hands over a version whose check passed", () => {
    saved.current = { data: { id: "v2", label: "v2", check: "passed" } };
    const onReady = saveKey();

    expect(onReady).toHaveBeenCalledTimes(1);
    expect(screen.getByText("v2 passed its check.")).toBeVisible();
  });

  it("reports a failed check with its reason", () => {
    saved.current = {
      data: {
        id: "v2",
        label: "v2",
        check: "failed",
        checkFailure: { message: "Bad key" },
      },
    };
    saveKey();

    expect(screen.getByRole("alert")).toHaveTextContent(
      "v2 didn't pass its check: Bad key",
    );
  });

  it("shows where the keys will be saved when told", () => {
    render(
      <AgentKeysForm
        agentId="a1"
        rows={[rejectedRow]}
        onReady={vi.fn()}
        savesOn="Saved on production."
      />,
    );

    expect(screen.getByText("Saved on production.")).toBeVisible();
  });
});

describe("AgentKeysForm rows", () => {
  beforeEach(() => {
    vi.useRealTimers();
    saved.current = {};
    change.mockReset();
  });

  it("asks for a missing file with an upload and saves it to the agent", () => {
    render(
      <AgentKeysForm
        agentId="a1"
        rows={[
          { name: FILE, reason: "missing", kind: "file" },
          { name: KEY, reason: "missing", kind: "value" },
        ]}
        onReady={vi.fn()}
      />,
    );
    const submit = screen.getByRole("button", {
      name: "Save to the agent and continue",
    });

    expect(screen.queryByLabelText(FILE)).toBeNull();
    fireEvent.change(screen.getByLabelText(KEY), {
      target: { value: "sk-new" },
    });
    expect(submit).toBeDisabled();

    fireEvent.change(screen.getByLabelText(`Credential file for ${FILE}`), {
      target: { files: [new File(["{}"], "sa.json")] },
    });
    expect(screen.getByText("sa.json")).toBeVisible();
    fireEvent.click(submit);

    expect(change).toHaveBeenCalledTimes(1);
    expect(change.mock.calls[0][0]).toEqual({
      kind: "credentials",
      secret_values: { [KEY]: "sk-new" },
      files: ["ref-1"],
    });
  });

  it("does not call a missing value rejected", () => {
    render(
      <AgentKeysForm
        agentId="a1"
        rows={[{ name: KEY, reason: "missing", kind: "value" }]}
        onReady={vi.fn()}
      />,
    );

    expect(screen.getByText("Update these values to continue")).toBeVisible();
    expect(screen.getByText("Missing")).toBeVisible();
    expect(screen.queryByText(/rejected/i)).toBeNull();
  });

  it("says the provider rejected keys it rejected", () => {
    render(
      <AgentKeysForm agentId="a1" rows={[rejectedRow]} onReady={vi.fn()} />,
    );

    expect(
      screen.getByText("The provider rejected the agent's keys"),
    ).toBeVisible();
    expect(screen.getByText("Rejected by the provider")).toBeVisible();
  });
});

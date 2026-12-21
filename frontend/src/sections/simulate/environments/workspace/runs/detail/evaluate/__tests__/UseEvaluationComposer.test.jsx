import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const checkAsk = vi.fn();
const launchAsk = vi.fn();
vi.mock("src/api/simulate-environments/runAsks", async (orig) => ({
  ...(await orig()),
  checkAsk: (...args) => checkAsk(...args),
  launchAsk: (...args) => launchAsk(...args),
}));

const offered = vi.fn();
vi.mock("src/api/simulate-environments/runEvaluations", () => ({
  useAskEvaluations: (...args) => offered(...args),
}));

const { default: UseEvaluationComposer } = await import(
  "../UseEvaluationComposer"
);

const CALLS = {
  count: 3,
  complete: true,
  failedIds: ["c1"],
  passedIds: ["c2", "c3"],
};
// The ask's own listing: applied first (with the environment's config id),
// each input with the kind the server proposes, or null.
const TASK = {
  name: "Task success v2",
  description: "Did the agent complete the task?",
  eval_config_id: "cfg-1",
  inputs: [
    { key: "output", label: "Output", kind: "transcript" },
    { key: "expected", label: "Expected", kind: "scenario" },
  ],
};
const AUDIO = {
  name: "Audio quality",
  description: "",
  eval_config_id: null,
  inputs: [{ key: "audio", label: "Audio", kind: null }],
};
const LISTED = (over = {}) => ({
  evaluations: [TASK, AUDIO],
  unavailable: null,
  isLoading: false,
  error: null,
  ...over,
});
// A check of an evaluation: graded by the agent evaluator, so priced on what
// it uses (no estimate) and held to the answers it shows.
const CHECK = {
  requested: 3,
  answers: 2,
  credits_estimate: null,
  priced_by_use: ["Task success v2"],
  refusal: null,
  questions: [
    {
      name: "Task success v2",
      kinds: ["transcript", "scenario"],
      fingerprint: "digest-1",
      ready: 2,
      unmeasured: 1,
      not_applicable: 0,
      by_kind: {
        scenario: {
          present: 2,
          not_applicable: 0,
          not_captured: { no_record: 1 },
        },
      },
    },
  ],
};

const renderComposer = (props = {}) => {
  const onLaunched = vi.fn();
  const onCancel = vi.fn();
  const utils = render(
    <UseEvaluationComposer
      executionId="ex1"
      runLabel="Run 2"
      calls={CALLS}
      onLaunched={onLaunched}
      onCancel={onCancel}
      {...props}
    />,
  );
  return { ...utils, onLaunched, onCancel };
};

// Checks wait out a 500 ms debounce: give each wait room past it.
const SLOW = { timeout: 3000 };
const evaluateButton = () => screen.getByRole("button", { name: /^Evaluate/ });

beforeEach(() => {
  checkAsk.mockReset();
  launchAsk.mockReset();
  offered.mockReset();
  checkAsk.mockResolvedValue(CHECK);
  launchAsk.mockResolvedValue({ id: "ask-new", status: "running" });
  offered.mockReturnValue(LISTED());
});

describe("UseEvaluationComposer", () => {
  it("lists applied and platform evaluations and reads the first one's inputs", async () => {
    const user = userEvent.setup();
    renderComposer();

    expect(screen.getByText(/isn't run again/)).toBeInTheDocument();
    expect(screen.getByText(/never rewritten/)).toBeInTheDocument();
    expect(
      screen.getByText("Did the agent complete the task?"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("combobox", { name: "Output reads" }),
    ).toHaveTextContent("Conversation");
    expect(
      screen.getByRole("combobox", { name: "Expected reads" }),
    ).toHaveTextContent("Caller's goal");

    await user.click(screen.getByRole("combobox", { name: "Evaluation" }));
    const list = within(screen.getByRole("listbox"));
    expect(list.getByText("Applied to this environment")).toBeInTheDocument();
    expect(list.getByText("Platform evaluations")).toBeInTheDocument();
    expect(list.getByText("Audio quality")).toBeInTheDocument();
  });

  it("checks with the evaluation and its mapping, then launches that check", async () => {
    const user = userEvent.setup();
    const { onLaunched } = renderComposer();

    await waitFor(
      () => expect(evaluateButton()).toHaveTextContent("Evaluate 2 trials"),
      SLOW,
    );
    expect(checkAsk).toHaveBeenCalledWith("ex1", {
      selection: { kind: "runs" },
      questions: [
        {
          configured_eval: { name: "Task success v2", eval_config_id: "cfg-1" },
          mapping: { output: "transcript", expected: "scenario" },
        },
      ],
    });
    // "1 trial can't be read", counted as skipped, with the way to see why.
    expect(screen.getByText(/1 trial can't be read/)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Show missing inputs" }),
    ).toBeInTheDocument();

    expect(screen.getByText(/priced on what it uses/)).toBeInTheDocument();

    expect(evaluateButton()).toBeEnabled();
    await user.click(evaluateButton());
    await waitFor(() => expect(onLaunched).toHaveBeenCalledWith("ask-new"));
    // The body it checked, and the check it showed, with its launch key.
    expect(launchAsk).toHaveBeenCalledTimes(1);
    expect(launchAsk).toHaveBeenCalledWith("ex1", checkAsk.mock.calls[0][1], {
      ...CHECK,
      launchKey: expect.any(String),
    });
  });

  it("checks again when the launch is refused because the number of answers changed", async () => {
    launchAsk.mockRejectedValueOnce({
      statusCode: 409,
      code: "answers_changed",
      message: "The number of answers this ask would make changed.",
    });
    const user = userEvent.setup();
    renderComposer();

    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
    await user.click(evaluateButton());

    expect(await screen.findByTestId("eval-error", {}, SLOW)).toHaveTextContent(
      "The number of answers",
    );
    await waitFor(() => expect(checkAsk).toHaveBeenCalledTimes(2), SLOW);
  });

  // The server holds a launch of one of the run's own evals to the digest its
  // check gave, so a refused digest is only replaced by checking again.
  it.each([
    ["question_changed", 409, "This eval was changed. Choose it again."],
    [
      "fingerprints_required",
      400,
      "Confirm what the check showed for this evaluation before launching.",
    ],
  ])(
    "checks again on %s, and launches what the new check showed",
    async (code, statusCode, message) => {
      const fresh = {
        ...CHECK,
        questions: [{ ...CHECK.questions[0], fingerprint: "digest-2" }],
      };
      checkAsk.mockResolvedValueOnce(CHECK).mockResolvedValue(fresh);
      launchAsk.mockRejectedValueOnce({ statusCode, code, message });
      const user = userEvent.setup();
      renderComposer();

      await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
      await user.click(evaluateButton());

      expect(
        await screen.findByTestId("eval-error", {}, SLOW),
      ).toHaveTextContent(message);
      await waitFor(() => expect(checkAsk).toHaveBeenCalledTimes(2), SLOW);
      await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
      await user.click(evaluateButton());

      expect(launchAsk).toHaveBeenCalledTimes(2);
      expect(launchAsk.mock.calls[1][2].questions[0].fingerprint).toBe(
        "digest-2",
      );
    },
  );

  it("keeps Evaluate disabled, and checks nothing, until every field is mapped", async () => {
    const user = userEvent.setup();
    renderComposer({
      // The server proposes nothing for Audio's input: the person has to choose.
      initial: { questions: [{ configured_eval: { name: "Audio quality" } }] },
    });

    expect(
      screen.getByRole("combobox", { name: "Audio reads" }),
    ).toHaveTextContent("Choose what it reads");
    expect(screen.getByTestId("eval-unmapped")).toBeInTheDocument();
    expect(evaluateButton()).toBeDisabled();
    await new Promise((resolve) => setTimeout(resolve, 800));
    expect(checkAsk).not.toHaveBeenCalled();

    await user.click(screen.getByRole("combobox", { name: "Audio reads" }));
    await user.click(screen.getByRole("option", { name: "Conversation" }));
    await waitFor(() => expect(checkAsk).toHaveBeenCalled(), SLOW);
    expect(checkAsk.mock.calls[0][1].questions[0].mapping).toEqual({
      audio: "transcript",
    });
    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
    expect(screen.queryByTestId("eval-unmapped")).not.toBeInTheDocument();
  });

  it("checks again when a field's read changes", async () => {
    const user = userEvent.setup();
    renderComposer();
    await waitFor(() => expect(checkAsk).toHaveBeenCalledTimes(1), SLOW);

    await user.click(screen.getByRole("combobox", { name: "Output reads" }));
    expect(
      screen.queryByRole("option", { name: "Conversation and tool calls" }),
    ).not.toBeInTheDocument();
    await user.click(screen.getByRole("option", { name: "Tool calls" }));
    await waitFor(() => expect(checkAsk).toHaveBeenCalledTimes(2), SLOW);
    const asked = checkAsk.mock.calls[1][1].questions[0];
    expect(asked.mapping).toEqual({
      output: "tool_calls",
      expected: "scenario",
    });
    expect(asked.kinds).toBeUndefined();
  });

  it("shows the check's refusal and keeps Evaluate disabled", async () => {
    checkAsk.mockResolvedValue({
      ...CHECK,
      refusal: {
        code: "eval_not_offered",
        message: "This eval can't be asked over saved calls yet.",
      },
    });
    renderComposer();
    expect(
      await screen.findByTestId("eval-refusal", {}, SLOW),
    ).toHaveTextContent("can't be asked over saved calls");
    expect(evaluateButton()).toBeDisabled();
  });

  it("checks again from the error when a check fails", async () => {
    checkAsk.mockRejectedValueOnce({ message: "Network Error" });
    const user = userEvent.setup();
    renderComposer();

    expect(await screen.findByTestId("eval-error", {}, SLOW)).toHaveTextContent(
      "Network Error",
    );
    expect(evaluateButton()).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "Check again" }));
    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
    expect(checkAsk).toHaveBeenCalledTimes(2);
  });

  // The screen keys on a refusal's code, whichever way it comes back: a coded
  // refusal says why and is not offered again as it stands.
  it("shows a coded refusal from the check with no Check again", async () => {
    checkAsk.mockRejectedValueOnce({
      statusCode: 409,
      code: "AGENT_EVALUATOR_UNAVAILABLE",
      message: "This install can't run configured evaluations.",
    });
    renderComposer();

    expect(await screen.findByTestId("eval-error", {}, SLOW)).toHaveTextContent(
      "can't run configured evaluations",
    );
    expect(
      screen.queryByRole("button", { name: "Check again" }),
    ).not.toBeInTheDocument();
    expect(evaluateButton()).toBeDisabled();
  });

  // A field error (400) is the server's sentence for the field, said without
  // its path; sent again unchanged it would fail the same way.
  it("shows a field error from the check as its sentence, with no Check again", async () => {
    checkAsk.mockRejectedValueOnce({
      statusCode: 400,
      status: false,
      type: "validation_error",
      code: "invalid",
      message: "questions: 0: mapping: At most 50 inputs.",
      attr: "questions",
      details: { questions: ["0: mapping: At most 50 inputs."] },
    });
    renderComposer();

    const alert = await screen.findByTestId("eval-error", {}, SLOW);
    expect(alert).toHaveTextContent(/^At most 50 inputs\.$/);
    expect(
      screen.queryByRole("button", { name: "Check again" }),
    ).not.toBeInTheDocument();
    expect(evaluateButton()).toBeDisabled();
  });

  it.each([
    ["the server failed", { statusCode: 500, code: "server_error" }],
    ["too many checks", { statusCode: 429, code: "throttled" }],
    [
      "parts not readable yet",
      { statusCode: 409, code: "evidence_unavailable" },
    ],
  ])("offers Check again when %s", async (_, failure) => {
    checkAsk.mockRejectedValueOnce({ ...failure, message: "Try once more." });
    const user = userEvent.setup();
    renderComposer();

    expect(await screen.findByTestId("eval-error", {}, SLOW)).toHaveTextContent(
      "Try once more.",
    );
    await user.click(screen.getByRole("button", { name: "Check again" }));
    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
    expect(checkAsk).toHaveBeenCalledTimes(2);
  });

  // A launch with no answer may have started an ask: the same evaluation of
  // the same trials, sent again from a new composer, carries the same key, so
  // it returns that ask rather than charging for another.
  it("says a launch with no answer may have started, reads the results again, and sends the same ask from a new composer", async () => {
    launchAsk.mockRejectedValueOnce({ message: "Network Error" });
    const user = userEvent.setup();
    const onMaybeLaunched = vi.fn();
    const first = renderComposer({
      executionId: "eval-key-1",
      onMaybeLaunched,
    });

    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
    await user.click(evaluateButton());
    expect(await screen.findByTestId("eval-error", {}, SLOW)).toHaveTextContent(
      /may have started/,
    );
    expect(onMaybeLaunched).toHaveBeenCalledTimes(1);
    expect(first.onLaunched).not.toHaveBeenCalled();
    first.unmount();

    const second = renderComposer({ executionId: "eval-key-1" });
    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
    await user.click(evaluateButton());
    await waitFor(
      () => expect(second.onLaunched).toHaveBeenCalledWith("ask-new"),
      SLOW,
    );
    expect(launchAsk.mock.calls[1][2].launchKey).toBe(
      launchAsk.mock.calls[0][2].launchKey,
    );
  });

  // The server holds an evaluation to the calls its grading time fits, and
  // says how many in its refusal: the screen states no limit of its own.
  it("checks a choice over 500 trials and shows the server's refusal", async () => {
    checkAsk.mockRejectedValueOnce({
      statusCode: 409,
      code: "too_long",
      message: "At most 136 calls fit them, and this selection has 600.",
      fits: 136,
    });
    renderComposer({ calls: { ...CALLS, count: 600 } });

    expect(await screen.findByTestId("eval-error", {}, SLOW)).toHaveTextContent(
      "At most 136 calls fit them",
    );
    expect(checkAsk).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/up to 500 trials/)).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Check again" }),
    ).not.toBeInTheDocument();
  });

  it("says an applied evaluation grades with its own settings", async () => {
    const user = userEvent.setup();
    renderComposer();
    expect(screen.getByText(/its own settings/)).toBeInTheDocument();

    await user.click(screen.getByRole("combobox", { name: "Evaluation" }));
    await user.click(screen.getByRole("option", { name: /Audio quality/ }));
    expect(screen.queryByText(/its own settings/)).not.toBeInTheDocument();
  });

  it("asks again with the evaluation and mapping a result used", async () => {
    renderComposer({
      initial: {
        questions: [
          {
            configured_eval: {
              name: "Task success v2",
              mapping: { output: "tool_calls", expected: "scenario" },
            },
          },
        ],
      },
    });

    expect(
      screen.getByRole("combobox", { name: "Output reads" }),
    ).toHaveTextContent("Tool calls");
    await waitFor(() => expect(checkAsk).toHaveBeenCalledTimes(1), SLOW);
    expect(checkAsk.mock.calls[0][1].questions[0].mapping).toEqual({
      output: "tool_calls",
      expected: "scenario",
    });
  });

  it("says so when the evaluation a result used is no longer offered, and picks none", async () => {
    renderComposer({
      initial: { questions: [{ configured_eval: { name: "Retired eval" } }] },
    });

    expect(screen.getByText(/Retired eval/)).toBeInTheDocument();
    expect(
      screen.getByRole("combobox", { name: "Evaluation" }),
    ).not.toHaveTextContent("Task success v2");
    expect(evaluateButton()).toBeDisabled();
    await new Promise((resolve) => setTimeout(resolve, 800));
    expect(checkAsk).not.toHaveBeenCalled();
  });

  it("names a missing part as the mapping does", async () => {
    const user = userEvent.setup();
    renderComposer();
    await user.click(
      await screen.findByRole("button", { name: "Show missing inputs" }, SLOW),
    );
    expect(screen.getAllByText("Caller's goal").length).toBeGreaterThan(1);
    expect(screen.queryByText("Scenario")).not.toBeInTheDocument();
  });

  it("lists skipped trial names in Show missing inputs when provided", async () => {
    const user = userEvent.setup();
    checkAsk.mockResolvedValueOnce({
      ...CHECK,
      questions: [
        {
          ...CHECK.questions[0],
          by_kind: {
            transcript: {
              present: 19,
              not_applicable: 0,
              not_captured: { no_record: 1 },
              trials_by_cause: {
                no_record: ["billing-handoff · Trial 1"],
              },
            },
          },
        },
      ],
    });
    renderComposer();
    await user.click(
      await screen.findByRole("button", { name: "Show missing inputs" }, SLOW),
    );
    expect(screen.getByText("billing-handoff · Trial 1")).toBeInTheDocument();
  });

  // The screen keys on the code, however it arrives: as the check's own
  // refusal (200) or as a refused check.
  it("offers Check again when billing didn't answer the check", async () => {
    checkAsk.mockResolvedValueOnce({
      ...CHECK,
      refusal: {
        code: "credit_check_unavailable",
        message: "Couldn't check your credits. Please retry in a moment.",
      },
    });
    const user = userEvent.setup();
    renderComposer();

    expect(
      await screen.findByTestId("eval-refusal", {}, SLOW),
    ).toHaveTextContent("retry in a moment");
    expect(evaluateButton()).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Check again" }));
    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
    expect(checkAsk).toHaveBeenCalledTimes(2);
  });

  it("offers Check again when the run isn't finished yet", async () => {
    checkAsk.mockRejectedValueOnce({
      statusCode: 409,
      code: "not_finished",
      message: "This run is still finishing. Try again in a moment.",
    });
    const user = userEvent.setup();
    renderComposer();

    expect(await screen.findByTestId("eval-error", {}, SLOW)).toHaveTextContent(
      "Try again in a moment.",
    );
    await user.click(screen.getByRole("button", { name: "Check again" }));
    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
    expect(checkAsk).toHaveBeenCalledTimes(2);
  });

  it("offers no Check again for a refusal in the check that stands", async () => {
    checkAsk.mockResolvedValueOnce({
      ...CHECK,
      refusal: { code: "no_credits", message: "Not enough credits." },
    });
    renderComposer();

    expect(
      await screen.findByTestId("eval-refusal", {}, SLOW),
    ).toHaveTextContent("Not enough credits.");
    expect(
      screen.queryByRole("button", { name: "Check again" }),
    ).not.toBeInTheDocument();
  });

  it("calls Cancel without checking or launching anything more", async () => {
    const user = userEvent.setup();
    const { onCancel, onLaunched } = renderComposer();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(launchAsk).not.toHaveBeenCalled();
    expect(onLaunched).not.toHaveBeenCalled();
  });

  it("reads the listing for this run, and says so when it is empty or can't be read", () => {
    const { unmount } = renderComposer();
    expect(offered).toHaveBeenCalledWith("ex1");
    unmount();

    offered.mockReturnValue(LISTED({ evaluations: [] }));
    const second = renderComposer();
    expect(screen.getByTestId("eval-none")).toBeInTheDocument();
    expect(evaluateButton()).toBeDisabled();
    second.unmount();

    offered.mockReturnValue(
      LISTED({ evaluations: undefined, error: new Error("Couldn't read it") }),
    );
    renderComposer();
    expect(screen.getByTestId("eval-offer-error")).toHaveTextContent(
      "Couldn't read it",
    );
  });

  it("says why the list is empty when the install can't run evaluations here", () => {
    offered.mockReturnValue(
      LISTED({
        evaluations: [],
        unavailable: {
          code: "AGENT_EVALUATOR_UNAVAILABLE",
          message: "This install can't run configured evaluations.",
        },
      }),
    );
    renderComposer();
    expect(screen.getByTestId("eval-unavailable")).toHaveTextContent(
      "can't run configured evaluations",
    );
    expect(screen.queryByTestId("eval-none")).not.toBeInTheDocument();
    expect(evaluateButton()).toBeDisabled();
    expect(checkAsk).not.toHaveBeenCalled();
  });

  it("explains why it can't run when the person may not", () => {
    renderComposer({ disabledReason: "Wait for this run to finish." });
    expect(
      screen.getByText("Wait for this run to finish."),
    ).toBeInTheDocument();
    expect(evaluateButton()).toBeDisabled();
    expect(checkAsk).not.toHaveBeenCalled();
  });

  // An earlier result about calls no built-in scope names (ticked in the run's
  // table, or sent through the API) doesn't keep their ids, so scoring it again
  // chooses no scope (never All in its place).
  it("scoring again about selected trials picks no scope", async () => {
    const user = userEvent.setup();
    renderComposer({
      initial: {
        selection_kind: "calls",
        note: "Selected trials",
        questions: [
          {
            configured_eval: {
              name: TASK.name,
              mapping: { output: "transcript", expected: "scenario" },
            },
          },
        ],
      },
    });

    expect(screen.getByTestId("eval-scope-lost")).toHaveTextContent(
      "Pick which trials to read. The earlier evaluation's selection isn't kept.",
    );
    expect(
      screen.getByText(/the cost shows once the trials are chosen/),
    ).toBeInTheDocument();
    // Past the check's debounce: still nothing sent.
    await new Promise((resolve) => setTimeout(resolve, 800));
    expect(checkAsk).not.toHaveBeenCalled();

    await user.click(screen.getByRole("combobox", { name: "Which trials" }));
    await user.click(screen.getByRole("option", { name: /All trials · 3/ }));

    await waitFor(() => expect(checkAsk).toHaveBeenCalled(), SLOW);
    expect(checkAsk.mock.calls.at(-1)[1].selection).toEqual({ kind: "runs" });
    expect(screen.queryByTestId("eval-scope-lost")).not.toBeInTheDocument();
  });
});

import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const checkAsk = vi.fn();
const launchAsk = vi.fn();
vi.mock("src/api/simulate-environments/runAsks", async (orig) => ({
  ...(await orig()),
  checkAsk: (...args) => checkAsk(...args),
  launchAsk: (...args) => launchAsk(...args),
}));

const { default: AskTrialsComposer } = await import("../AskTrialsComposer");

// A run of three trials: one failed its task checks, two passed.
const CALLS = {
  count: 3,
  complete: true,
  failedIds: ["c1"],
  passedIds: ["c2", "c3"],
};
const CHECK = {
  requested: 3,
  answers: 3,
  credits_estimate: 0.33,
  priced_by_use: [],
  refusal: null,
  questions: [
    {
      name: "Did the agent explain its decision clearly?",
      kinds: ["transcript"],
      ready: 3,
      unmeasured: 0,
      not_applicable: 0,
      by_kind: {},
    },
  ],
};

const renderComposer = (props = {}) => {
  const onLaunched = vi.fn();
  const utils = render(
    <AskTrialsComposer
      executionId="ex1"
      runLabel="Run 2"
      calls={CALLS}
      onLaunched={onLaunched}
      {...props}
    />,
  );
  return { ...utils, onLaunched };
};

// Checks wait out a 500 ms debounce: give each wait room past it.
const SLOW = { timeout: 3000 };

const evaluateButton = () => screen.getByRole("button", { name: /^Evaluate/ });

beforeEach(() => {
  checkAsk.mockReset();
  launchAsk.mockReset();
  checkAsk.mockResolvedValue(CHECK);
  launchAsk.mockResolvedValue({ id: "ask-new", status: "running" });
});

describe("AskTrialsComposer", () => {
  it("keeps Evaluate disabled, and checks nothing, until a question is typed", async () => {
    const user = userEvent.setup();
    renderComposer();

    expect(evaluateButton()).toHaveTextContent("Evaluate 3 trials");
    expect(evaluateButton()).toBeDisabled();
    expect(checkAsk).not.toHaveBeenCalled();

    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Did the agent explain its decision clearly?",
    );

    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
    // One check once the typing stops, not one a key.
    expect(checkAsk).toHaveBeenCalledTimes(1);
    const [executionId, body] = checkAsk.mock.calls[0];
    expect(executionId).toBe("ex1");
    expect(body).toEqual({
      selection: { kind: "runs" },
      questions: [
        {
          question: "Did the agent explain its decision clearly?",
          answer_type: "yes_no",
          kinds: ["transcript"],
        },
      ],
    });
    // The check's 0.33 is cents.
    expect(screen.getByText(/about 0\.0033 credits/)).toBeInTheDocument();
  });

  it("takes up to five questions", async () => {
    const user = userEvent.setup();
    renderComposer();

    const add = () =>
      screen.getByRole("button", { name: "Add another question" });
    for (let i = 0; i < 4; i += 1) await user.click(add());

    expect(
      screen.getByRole("textbox", { name: "Question 5" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Add another question" }),
    ).not.toBeInTheDocument();
  });

  it("takes up to eight categories a question", async () => {
    const user = userEvent.setup();
    renderComposer();

    await user.click(screen.getByRole("button", { name: "Categories" }));
    const input = screen.getByRole("textbox", { name: "Add category" });
    for (let i = 1; i <= 8; i += 1)
      await user.type(input, `Answer ${i}{Enter}`);

    expect(input).toBeDisabled();
    expect(input).toHaveAttribute("placeholder", "Up to 8 categories");
    expect(screen.getByText("Answer 8")).toBeInTheDocument();
  });

  it("fills the next empty question from Try one", async () => {
    const user = userEvent.setup();
    renderComposer();

    await user.click(
      screen.getByRole("button", { name: "How did the conversation end?" }),
    );

    expect(screen.getByRole("textbox", { name: "Question 1" })).toHaveValue(
      "How did the conversation end?",
    );
  });

  it("asks about the failed trials by their ids", async () => {
    const user = userEvent.setup();
    renderComposer();

    await user.click(screen.getByRole("combobox", { name: "Which trials" }));
    await user.click(screen.getByRole("option", { name: /Failed trials · 1/ }));
    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );

    await waitFor(() => expect(checkAsk).toHaveBeenCalled(), SLOW);
    expect(checkAsk.mock.calls.at(-1)[1].selection).toEqual({
      kind: "calls",
      call_ids: ["c1"],
      note: "Failed trials",
    });
  });

  it("shows a refusal and keeps Evaluate disabled", async () => {
    checkAsk.mockResolvedValue({
      ...CHECK,
      refusal: { code: "too_many_calls", message: "Too many calls." },
    });
    const user = userEvent.setup();
    renderComposer();

    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );

    expect(
      await screen.findByTestId("ask-refusal", {}, SLOW),
    ).toHaveTextContent("Too many calls.");
    expect(evaluateButton()).toBeDisabled();
  });

  it("launches what the check showed, with its launch key, and opens it", async () => {
    const user = userEvent.setup();
    const { onLaunched } = renderComposer();

    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );
    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
    await user.click(evaluateButton());

    await waitFor(
      () => expect(onLaunched).toHaveBeenCalledWith("ask-new"),
      SLOW,
    );
    const [, , check] = launchAsk.mock.calls[0];
    expect(check.requested).toBe(3);
    expect(check.launchKey).toEqual(expect.any(String));
  });

  it("checks again when the launch is refused as out of date", async () => {
    launchAsk.mockRejectedValueOnce({
      statusCode: 409,
      code: "cost_changed",
      message: "The price changed. Check the new one.",
    });
    const user = userEvent.setup();
    renderComposer();

    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );
    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
    await user.click(evaluateButton());

    expect(await screen.findByTestId("ask-error", {}, SLOW)).toHaveTextContent(
      "The price changed.",
    );
    await waitFor(() => expect(checkAsk).toHaveBeenCalledTimes(2), SLOW);
  });

  // A launch with no answer may have started an ask: until the server answers
  // one, the same request carries the same key, so it returns that ask rather
  // than charging for another.
  it("keeps the launch key through a lost launch and a re-check, until a launch is answered", async () => {
    launchAsk
      .mockRejectedValueOnce({ message: "Network Error" })
      .mockRejectedValueOnce({
        statusCode: 409,
        code: "cost_changed",
        message: "The price changed. Check the new one.",
      });
    const user = userEvent.setup();
    renderComposer({ executionId: "ask-key-1" });

    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );
    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
    await user.click(evaluateButton());
    await screen.findByTestId("ask-error", {}, SLOW);
    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
    await user.click(evaluateButton());
    await waitFor(() => expect(launchAsk).toHaveBeenCalledTimes(2), SLOW);
    const keyOf = (n) => launchAsk.mock.calls[n][2].launchKey;
    expect(keyOf(1)).toBe(keyOf(0));

    // Out of date: a new check, and still the same ask.
    await waitFor(() => expect(checkAsk).toHaveBeenCalledTimes(2), SLOW);
    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
    await user.click(evaluateButton());
    await waitFor(() => expect(launchAsk).toHaveBeenCalledTimes(3), SLOW);
    expect(keyOf(2)).toBe(keyOf(0));
  });

  it("says a launch with no answer may have started, reads the results again, and sends the same ask from a new composer", async () => {
    launchAsk.mockRejectedValueOnce({ message: "Network Error" });
    const user = userEvent.setup();
    const onMaybeLaunched = vi.fn();
    const first = renderComposer({ executionId: "ask-key-2", onMaybeLaunched });

    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );
    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
    await user.click(evaluateButton());
    expect(await screen.findByTestId("ask-error", {}, SLOW)).toHaveTextContent(
      /may have started/,
    );
    expect(onMaybeLaunched).toHaveBeenCalledTimes(1);
    expect(first.onLaunched).not.toHaveBeenCalled();

    // An edit is another request, with its own key: the warning stays.
    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      " Or calm?",
    );
    expect(screen.getByText(/may have started/)).toBeInTheDocument();
    first.unmount();

    // Cancelled and opened again: still said, and the same question is the
    // same ask.
    const second = renderComposer({ executionId: "ask-key-2" });
    expect(screen.getByText(/may have started/)).toBeInTheDocument();
    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );
    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
    await user.click(evaluateButton());
    await waitFor(
      () => expect(second.onLaunched).toHaveBeenCalledWith("ask-new"),
      SLOW,
    );
    expect(launchAsk.mock.calls[1][2].launchKey).toBe(
      launchAsk.mock.calls[0][2].launchKey,
    );
    // Answered: nothing is left in doubt.
    await waitFor(() =>
      expect(screen.queryByText(/may have started/)).not.toBeInTheDocument(),
    );
  });

  it("launches once when Evaluate is pressed twice", async () => {
    let finish;
    launchAsk.mockImplementation(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    // The second press lands on a disabled button, which user-event would refuse.
    const user = userEvent.setup({ pointerEventsCheck: 0 });
    const { onLaunched } = renderComposer();

    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );
    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
    // The same button both times: after the first press it reads "Starting…".
    const button = evaluateButton();
    await user.click(button);
    await user.click(button);
    finish({ id: "ask-new", status: "running" });

    await waitFor(
      () => expect(onLaunched).toHaveBeenCalledWith("ask-new"),
      SLOW,
    );
    expect(launchAsk).toHaveBeenCalledTimes(1);
  });

  it("checks again from the error when a check fails", async () => {
    checkAsk.mockRejectedValueOnce({ message: "Network Error" });
    const user = userEvent.setup();
    renderComposer();

    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );
    expect(await screen.findByTestId("ask-error", {}, SLOW)).toHaveTextContent(
      "Network Error",
    );
    expect(evaluateButton()).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "Check again" }));
    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
    expect(checkAsk).toHaveBeenCalledTimes(2);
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

    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );
    expect(await screen.findByTestId("ask-error", {}, SLOW)).toHaveTextContent(
      "Try once more.",
    );
    await user.click(screen.getByRole("button", { name: "Check again" }));
    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
    expect(checkAsk).toHaveBeenCalledTimes(2);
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
    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );

    expect(
      await screen.findByTestId("ask-refusal", {}, SLOW),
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
    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );

    expect(await screen.findByTestId("ask-error", {}, SLOW)).toHaveTextContent(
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
    const user = userEvent.setup();
    renderComposer();
    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );

    expect(
      await screen.findByTestId("ask-refusal", {}, SLOW),
    ).toHaveTextContent("Not enough credits.");
    expect(
      screen.queryByRole("button", { name: "Check again" }),
    ).not.toBeInTheDocument();
  });

  it("offers no Check again for a refusal that would fail the same way", async () => {
    checkAsk.mockRejectedValueOnce({
      statusCode: 400,
      code: "question_invalid",
      message: "A question can't be empty.",
    });
    const user = userEvent.setup();
    renderComposer();

    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );
    expect(await screen.findByTestId("ask-error", {}, SLOW)).toHaveTextContent(
      "A question can't be empty.",
    );
    expect(
      screen.queryByRole("button", { name: "Check again" }),
    ).not.toBeInTheDocument();
  });

  // An ask gives up to 1,000 answers (trials times questions): 300 trials
  // take 3 questions.
  it("offers only as many questions as the answer cap leaves", async () => {
    const user = userEvent.setup();
    renderComposer({
      calls: { ...CALLS, count: 300, complete: false },
    });

    expect(screen.getByText(/Up to 3 for 300 trials/)).toBeInTheDocument();
    const add = screen.getByRole("button", { name: "Add another question" });
    await user.click(add);
    await user.click(add);
    expect(
      screen.getAllByRole("textbox", { name: /^Question \d$/ }),
    ).toHaveLength(3);
    expect(
      screen.queryByRole("button", { name: "Add another question" }),
    ).not.toBeInTheDocument();
  });

  it("says a category question asked again comes without its definitions", () => {
    renderComposer({
      initial: {
        note: "",
        questions: [
          {
            name: "How did it end?",
            answer_type: "category",
            labels: ["Resolved", "Other"],
            kinds: ["transcript"],
          },
        ],
      },
    });
    expect(screen.getByTestId("ask-again-definitions")).toHaveTextContent(
      "Category definitions aren't kept with a result",
    );
  });

  it("says why a viewer can't ask, and checks nothing", async () => {
    const user = userEvent.setup();
    renderComposer({
      disabledReason: "You don't have permission to ask about this run.",
    });

    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );

    expect(
      screen.getByText("You don't have permission to ask about this run."),
    ).toBeInTheDocument();
    expect(evaluateButton()).toBeDisabled();
    expect(checkAsk).not.toHaveBeenCalled();
  });

  // B1
  it("asks about the selected trials by their ids", async () => {
    const user = userEvent.setup();
    renderComposer({ selectedIds: ["c2", "c3"] });

    expect(
      screen.getByRole("combobox", { name: "Which trials" }),
    ).toHaveTextContent("Selected trials · 2");
    expect(evaluateButton()).toHaveTextContent("Evaluate 2 trials");

    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );

    await waitFor(() => expect(checkAsk).toHaveBeenCalled(), SLOW);
    expect(checkAsk.mock.calls.at(-1)[1].selection).toEqual({
      kind: "calls",
      call_ids: ["c2", "c3"],
      note: "Selected trials",
    });
  });

  // B2 (guard: passes on the base)
  it("offers no Selected option without ticked calls", async () => {
    const user = userEvent.setup();
    renderComposer();

    await user.click(screen.getByRole("combobox", { name: "Which trials" }));

    expect(
      screen.queryByRole("option", { name: /Selected trials/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: /All trials · 3/ }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: /Failed trials · 1/ }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: /Passed trials · 2/ }),
    ).toBeInTheDocument();
  });

  // B3
  it("asking again about selected trials picks no scope", async () => {
    const user = userEvent.setup();
    renderComposer({
      initial: {
        selection_kind: "calls",
        note: "Selected trials",
        questions: [
          {
            name: "Was the caller upset?",
            answer_type: "yes_no",
            kinds: ["transcript"],
          },
        ],
      },
    });

    expect(screen.getByTestId("ask-scope-lost")).toHaveTextContent(
      "Pick which trials to read. The earlier ask's selection isn't kept.",
    );
    // Past the check's debounce: still nothing sent.
    await new Promise((resolve) => setTimeout(resolve, 800));
    expect(checkAsk).not.toHaveBeenCalled();

    await user.click(screen.getByRole("combobox", { name: "Which trials" }));
    await user.click(screen.getByRole("option", { name: /All trials · 3/ }));

    await waitFor(() => expect(checkAsk).toHaveBeenCalled(), SLOW);
    expect(checkAsk.mock.calls.at(-1)[1].selection).toEqual({ kind: "runs" });
    expect(screen.queryByTestId("ask-scope-lost")).not.toBeInTheDocument();
  });

  // B4
  it("says the selected trials were used once it launches on them", async () => {
    const user = userEvent.setup();
    const onSelectionUsed = vi.fn();
    const { onLaunched } = renderComposer({
      selectedIds: ["c2", "c3"],
      onSelectionUsed,
    });
    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );
    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);

    await user.click(evaluateButton());

    await waitFor(
      () => expect(onLaunched).toHaveBeenCalledWith("ask-new"),
      SLOW,
    );
    expect(onSelectionUsed).toHaveBeenCalledTimes(1);
  });

  // B5 (guard: passes on the base)
  it("doesn't say the selection was used when it launches on All", async () => {
    const user = userEvent.setup();
    const onSelectionUsed = vi.fn();
    const { onLaunched } = renderComposer({
      selectedIds: ["c2"],
      onSelectionUsed,
    });
    await user.click(screen.getByRole("combobox", { name: "Which trials" }));
    await user.click(screen.getByRole("option", { name: /All trials · 3/ }));
    await user.type(
      screen.getByRole("textbox", { name: "Question 1" }),
      "Was the caller upset?",
    );
    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);

    await user.click(evaluateButton());

    await waitFor(
      () => expect(onLaunched).toHaveBeenCalledWith("ask-new"),
      SLOW,
    );
    expect(onSelectionUsed).not.toHaveBeenCalled();
  });
});

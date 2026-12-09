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
    expect(screen.getByText(/about 0.33 credits/)).toBeInTheDocument();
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

  it("sends a retried launch with the check's launch key, and a new check mints a new one", async () => {
    launchAsk
      .mockRejectedValueOnce({ message: "Network Error" })
      .mockRejectedValueOnce({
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
    // Lost: the person presses again, and the same ask is asked for.
    await user.click(evaluateButton());
    await screen.findByTestId("ask-error", {}, SLOW);
    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
    await user.click(evaluateButton());
    await waitFor(() => expect(launchAsk).toHaveBeenCalledTimes(2), SLOW);
    const keyOf = (n) => launchAsk.mock.calls[n][2].launchKey;
    expect(keyOf(1)).toBe(keyOf(0));

    // Out of date: a new check, so a new ask.
    await waitFor(() => expect(checkAsk).toHaveBeenCalledTimes(2), SLOW);
    await waitFor(() => expect(evaluateButton()).toBeEnabled(), SLOW);
    await user.click(evaluateButton());
    await waitFor(() => expect(launchAsk).toHaveBeenCalledTimes(3), SLOW);
    expect(keyOf(2)).not.toBe(keyOf(0));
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

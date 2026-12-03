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
});

import React from "react";
import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import ConfirmationCard from "../ConfirmationCard";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const base = {
  question_id: "q1",
  calls: [{ tool_name: "delete_dataset", text: "Delete dataset tickets-a" }],
  also_covers: [],
  destructive: false,
  status: "open",
  answer: null,
};

function show(question = {}, props = {}) {
  const onAnswer = vi.fn();
  const card = (more = {}, moreProps = {}) => (
    <ConfirmationCard
      question={{ ...base, ...question, ...more }}
      onAnswer={onAnswer}
      {...props}
      {...moreProps}
    />
  );
  const view = render(card());
  return {
    onAnswer,
    ...view,
    update: (...args) => view.rerender(card(...args)),
  };
}

const confirm = (name = "Confirm") => screen.getByRole("button", { name });
const cancel = () => screen.getByRole("button", { name: "Cancel" });

describe("ConfirmationCard", () => {
  it("shows what will happen and answers with the question's id", () => {
    const { onAnswer } = show({
      also_covers: ["update dataset", "add columns"],
    });
    expect(screen.getByText("Delete dataset tickets-a")).toBeInTheDocument();
    expect(
      screen.getByText("Also covers: update dataset, add columns"),
    ).toBeInTheDocument();

    fireEvent.click(confirm());
    fireEvent.click(cancel());
    expect(onAnswer.mock.calls).toEqual([
      ["q1", "confirm"],
      ["q1", "cancel"],
    ]);
  });

  it("a delete has a red button that says what it deletes", () => {
    show({ destructive: true });
    expect(confirm("Delete dataset tickets-a")).toHaveClass(
      "MuiButton-containedError",
    );
    expect(cancel()).not.toHaveClass("MuiButton-containedError");
  });

  it("a delete beside a creation has a red button that says Confirm", () => {
    show({
      calls: [
        { tool_name: "delete_dataset", text: "Delete dataset tickets-a" },
        { tool_name: "create_dashboard", text: "Create dashboard Latency" },
      ],
      destructive: true,
    });
    expect(screen.getAllByRole("listitem")).toHaveLength(2);
    expect(confirm()).toHaveClass("MuiButton-containedError");
    expect(screen.queryByRole("button", { name: /Delete/ })).toBeNull();
  });

  it("any other change has the ordinary main button", () => {
    show();
    expect(confirm()).toHaveClass("MuiButton-containedPrimary");
  });

  it("names the group, describes both buttons with the calls, and takes no focus", async () => {
    show();
    const group = screen.getByRole("group", { name: "Should Falcon do this?" });
    expect(document.body).toHaveFocus();
    for (const button of [confirm(), cancel()]) {
      expect(button).toHaveAccessibleDescription("Delete dataset tickets-a");
      expect(group).toContainElement(button);
    }

    const user = userEvent.setup();
    await user.tab();
    expect(confirm()).toHaveFocus();
    await user.tab();
    expect(cancel()).toHaveFocus();
  });

  it("Enter with the focus elsewhere answers nothing", async () => {
    const { onAnswer } = show();
    await userEvent.setup().keyboard("{Enter}");
    expect(onAnswer).not.toHaveBeenCalled();
  });

  it("while an answer is on its way both buttons are off and one shows it", () => {
    show({ status: "sending", answer: "confirm" });
    expect(confirm()).toBeDisabled();
    expect(cancel()).toBeDisabled();
    expect(within(confirm()).getByRole("progressbar")).toBeInTheDocument();
    expect(within(cancel()).queryByRole("progressbar")).toBeNull();
    expect(screen.getByRole("group")).toHaveAttribute("aria-busy", "true");
  });

  it("while Falcon runs both buttons are off and none shows work", () => {
    show({}, { busy: true });
    expect(confirm()).toBeDisabled();
    expect(cancel()).toBeDisabled();
    expect(screen.queryByRole("progressbar")).toBeNull();
  });

  it.each([
    ["confirm", "Confirmed"],
    ["cancel", "Cancelled"],
    [null, "Answered in the chat"],
  ])("after the answer %s it says %s", (answer, label) => {
    show({ status: "closed", answer });
    expect(screen.getByText(label)).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.getByText("Delete dataset tickets-a")).toBeInTheDocument();
  });

  it("keeps the keyboard's place when the clicked button goes away", async () => {
    const { update } = show();
    const user = userEvent.setup();
    await user.tab();
    await user.keyboard("{Enter}");
    update({ status: "sending", answer: "confirm" });
    update({ status: "closed", answer: "confirm" });
    expect(screen.getByText("Confirmed").parentElement).toHaveFocus();
  });

  it("does not take the focus when the answer came from elsewhere", () => {
    const { update } = show();
    update({ status: "closed" });
    expect(document.body).toHaveFocus();
  });

  it("shows ten calls with long names, each in full", () => {
    const calls = Array.from({ length: 10 }, (_, i) => ({
      tool_name: "delete_dataset",
      text: `Delete dataset ${i}-${"n".repeat(300)}`,
    }));
    show({ calls, destructive: true });
    expect(
      screen.getByText("Should Falcon do these 10 things?"),
    ).toBeInTheDocument();
    expect(screen.getAllByRole("listitem").map((li) => li.textContent)).toEqual(
      calls.map((c) => c.text),
    );
    expect(confirm("Delete")).toBeInTheDocument();
  });

  it("shows a customer's text as text: no HTML, no links", () => {
    const text =
      "Delete <img src=x onerror=alert(1)> [here](https://evil.example) **now**";
    const { container } = show({ calls: [{ tool_name: "t", text }] });
    expect(screen.getByRole("listitem")).toHaveTextContent(text);
    expect(container.querySelector("img, a, strong")).toBeNull();
  });

  it("a red button that cannot show the whole name says Delete", () => {
    const width = vi
      .spyOn(HTMLElement.prototype, "scrollWidth", "get")
      .mockReturnValue(300);
    show({ destructive: true });
    width.mockRestore();
    expect(confirm("Delete")).toBeInTheDocument();
    expect(screen.getByRole("listitem")).toHaveTextContent(
      "Delete dataset tickets-a",
    );
  });

  it("draws the server's code marks, with their text as it is", () => {
    const { container } = show({
      calls: [
        { tool_name: "t", text: '`delete_dataset` with `{"a":"<b>x</b>"}`' },
      ],
    });
    expect(
      [...container.querySelectorAll("code")].map((c) => c.textContent),
    ).toEqual(["delete_dataset", '{"a":"<b>x</b>"}']);
  });
});

describe("ConfirmationCard details", () => {
  const RENAME = "Rename dataset tickets-a to tickets-b";
  const ARGS = '{"dataset_id": "3f0c", "name": "tickets-b"}';
  const call = (more) => ({
    tool_name: "update_dataset",
    text: RENAME,
    details: ARGS,
    details_open: false,
    ...more,
  });
  const toggle = (text = RENAME) =>
    screen.getByRole("button", { name: `Details: ${text}` });
  const box = () => screen.queryByRole("region");

  it("are folded, and open and fold with the keyboard", async () => {
    const { onAnswer } = show({ calls: [call()] });
    expect(box()).toBeNull();
    expect(toggle()).toHaveAttribute("aria-expanded", "false");
    expect(toggle()).toHaveTextContent("Details");

    const user = userEvent.setup();
    await user.tab();
    expect(toggle()).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(toggle()).toHaveAttribute("aria-expanded", "true");
    expect(toggle()).toHaveAttribute("aria-controls", box().id);
    expect(box()).toHaveTextContent(ARGS);
    expect(box()).toHaveAccessibleName(`Details: ${RENAME}`);

    await user.keyboard(" ");
    expect(box()).toBeNull();
    expect(onAnswer).not.toHaveBeenCalled();
  });

  it("each call has its own, and the buttons are described by the sentences", () => {
    const other = "Send a message to #support";
    show({ calls: [call(), call({ text: other, details: "hello" })] });
    fireEvent.click(toggle(other));
    expect(screen.getAllByRole("region")).toHaveLength(1);
    expect(box()).toHaveTextContent("hello");
    expect(confirm()).toHaveAccessibleDescription(`${RENAME} ${other}`);
  });

  it("a call without details has none to open", () => {
    show();
    expect(screen.getAllByRole("button")).toHaveLength(2);
  });

  it("what goes out to others is open at once, and can be folded", () => {
    show({ calls: [call({ details_open: true })] });
    expect(box()).toHaveTextContent(ARGS);
    expect(toggle()).toHaveAttribute("aria-expanded", "true");
    fireEvent.click(toggle());
    expect(box()).toBeNull();
  });

  it("a long text shows its start at once and says how much more there is", () => {
    // The 600th character is the first half of an emoji.
    const details = `${"a".repeat(599)}\u{1F600}${"b".repeat(1500)}`;
    show({ calls: [call({ details, details_open: true })] });
    expect(box().textContent).toBe(`${"a".repeat(599)}…`);
    expect(
      screen.getByText("1,502 more characters in Details"),
    ).toBeInTheDocument();
    expect(toggle()).toHaveAttribute("aria-expanded", "false");

    fireEvent.click(toggle());
    expect(box().textContent).toBe(details);
    expect(screen.queryByText(/more characters/)).toBeNull();
  });

  it("copies all of a long text, also while only its start shows", async () => {
    const writeText = vi.fn().mockResolvedValue();
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
    const details = "x".repeat(2000);
    show({ calls: [call({ details, details_open: true })] });
    fireEvent.click(screen.getByRole("button", { name: "Copy details" }));
    expect(writeText).toHaveBeenCalledWith(details);
    expect(await screen.findByText("Copied")).toBeInTheDocument();
    vi.unstubAllGlobals();
  });

  it("shows them as text: no HTML, no links, no code marks", () => {
    const details = "<img src=x> [a](https://evil.example) `b`";
    show({ calls: [call({ details, details_open: true })] });
    expect(box().textContent).toBe(details);
    expect(box().children).toHaveLength(0);
  });

  it("can still be read after the answer", () => {
    show({ calls: [call()], status: "closed", answer: "confirm" });
    fireEvent.click(toggle());
    expect(box()).toHaveTextContent(ARGS);
  });

  it("an answered question that could not be read shows the answer alone", () => {
    show({ question_id: null, calls: [], status: "closed", answer: "cancel" });
    expect(screen.getByText("Cancelled")).toBeInTheDocument();
    expect(screen.queryByRole("group")).toBeNull();
  });
});

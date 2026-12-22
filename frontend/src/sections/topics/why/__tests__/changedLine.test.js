import { afterEach, describe, expect, it } from "vitest";
import { changedLine, hasLines, stemsOf } from "../changedLine";

// A prompt diff as PromptDiff draws it: one node per line with its op.
function diffOf(lines) {
  const diff = document.createElement("div");
  diff.setAttribute("data-testid", "why-prompt-diff");
  lines.forEach(([op, text, hot]) => {
    const line = document.createElement("div");
    line.setAttribute("data-op", op);
    if (hot) line.setAttribute("data-hot", "true");
    line.textContent = text;
    diff.appendChild(line);
  });
  document.body.appendChild(diff);
  return diff;
}

const REPLY =
  "Done. I've refunded the charge; it should reach your account within a week.";

afterEach(() => {
  document.body.innerHTML = "";
});

describe("changedLine", () => {
  it("points at the added line the failing reply follows, not the first", () => {
    const diff = diffOf([
      ["same", "You are a support agent."],
      ["add", "Ask the customer to confirm the order number before lookup."],
      ["add", "Confirm the refund once the refund tool replies."],
      ["del", "Confirm the refund to the customer."],
    ]);
    expect(changedLine(diff, REPLY).textContent).toBe(
      "Confirm the refund once the refund tool replies.",
    );
  });

  it("takes the only changed line, as a fresh run's one long paragraph", () => {
    const diff = diffOf([
      ["del", "Help the customer with refunds."],
      ["add", "Help the customer. Confirm the refund once the tool replies."],
    ]);
    expect(changedLine(diff, "Sure, take your time.").textContent).toBe(
      "Help the customer. Confirm the refund once the tool replies.",
    );
  });

  it("falls back to removed lines when nothing was added", () => {
    const diff = diffOf([
      ["same", "Be brief."],
      ["del", "Offer to move bookings."],
    ]);
    expect(changedLine(diff, "No.").getAttribute("data-op")).toBe("del");
  });

  it("outlines the whole diff when no line is clearly the one", () => {
    const tie = diffOf([
      ["add", "Check the refund status."],
      ["add", "Explain the refund policy."],
    ]);
    expect(changedLine(tie, REPLY)).toBe(tie);
    const none = diffOf([
      ["add", "Greet the caller by name."],
      ["add", "Offer the next free slot."],
    ]);
    expect(changedLine(none, REPLY)).toBe(none);
  });

  it("prefers a line the page marks hot", () => {
    const diff = diffOf([
      ["add", "Confirm the refund once the refund tool replies."],
      ["add", "Ask for the order number.", true],
    ]);
    expect(changedLine(diff, REPLY).textContent).toBe(
      "Ask for the order number.",
    );
  });

  it("has nothing to point at in a diff with no changed line", () => {
    const diff = diffOf([["same", "Be brief."]]);
    expect(hasLines(diff)).toBe(false);
    expect(changedLine(diff, REPLY)).toBeNull();
  });

  it("compares words by stem and leaves common ones out", () => {
    expect([...stemsOf("The refunded charges, and the refund!")]).toEqual([
      "refun",
      "charg",
    ]);
  });
});

// The Agent harness card is offered in step 1, opens its harness list and
// each harness opens its setup; it is no longer a greyed card.
import { describe, expect, it } from "vitest";
import {
  HELD_SOURCE_CARDS,
  cardUnavailableReason,
  entriesFor,
  isOffered,
  runSourceCard,
  stepCard,
  stepCardsFor,
} from "../catalog";
import { CATALOG_CARDS, opensLevel3, pickCard } from "../sourceModel";

describe("the Agent harness card", () => {
  it("is offered, not held", () => {
    expect(HELD_SOURCE_CARDS.map((c) => c.id)).toEqual(["code"]);
    const card = runSourceCard("harness");
    expect(card).toMatchObject({ id: "harness", title: "Agent harness" });
    expect(card.held).toBeFalsy();
    expect(stepCard("harness")).toBe(card);
    expect(cardUnavailableReason(card)).toBeNull();
  });

  it("is listed after the other offered cards and before the held ones", () => {
    const ids = (kind) => stepCardsFor(kind, null).cards.map((c) => c.id);
    expect(ids("rows")).toEqual([
      "prompt",
      "agent",
      "running",
      "harness",
      "voice",
      "code",
    ]);
  });

  it("lists the harnesses behind it, each opening its setup", () => {
    const ids = entriesFor("harness").map((e) => e.id);
    expect(ids).toEqual(
      expect.arrayContaining(["claude_code", "codex_cli", "gemini_cli"]),
    );
    ids.forEach((id) => {
      expect(isOffered(id), id).toBe(true);
      expect(opensLevel3(id), id).toBe(true);
    });
    expect(CATALOG_CARDS).toContain("harness");
    expect(pickCard({ level: 1 }, "harness")).toMatchObject({
      level: 2,
      card: "harness",
    });
  });
});

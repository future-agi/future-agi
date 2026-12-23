// The Agent harness card is offered in step 1, opens its harness list and
// each harness opens its setup; it is no longer a greyed card. A launch build
// leaves it out: nothing on the server starts a harness
// (futureagi/model_hub/services/harness_experiment_source.py).
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import {
  HELD_SOURCE_CARDS,
  cardUnavailableReason,
  catalogEntry,
  entriesFor,
  isOffered,
  runSourceCard,
  searchCatalog,
  searchStepCards,
  stepCard,
  stepCardsFor,
  stepWayNames,
} from "../catalog";
import {
  CATALOG_CARDS,
  opensLevel3,
  pickCard,
  pickEntry,
  pickerFromParams,
} from "../sourceModel";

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

describe("the Agent harness card in a launch build", () => {
  beforeEach(() =>
    setLaunchOverrideForTest({ launch: true, experimentsBasic: true }),
  );
  afterEach(() => setLaunchOverrideForTest(null));

  it.each(["rows", "task_suite", "conversations", "scenarios"])(
    "is not listed in step 1 for %s, next to the cards that run",
    (kind) => {
      const ids = stepCardsFor(kind, null).cards.map((c) => c.id);
      expect(ids).not.toContain("harness");
      expect(ids).toEqual(
        expect.arrayContaining(["prompt", "agent", "running", "voice"]),
      );
    },
  );

  it("has no entry to pick, search, suggest or count", () => {
    expect(entriesFor("harness")).toEqual([]);
    expect(isOffered("claude_code")).toBe(false);
    expect(opensLevel3("claude_code")).toBe(false);
    expect(searchStepCards("harness")).toEqual([]);
    expect(searchStepCards("claude code")).toEqual([]);
    expect(searchCatalog("").filter((e) => e.kind === "harness")).toEqual([]);
    expect(stepWayNames()).not.toContain("Agent harness");
    expect(stepWayNames()).not.toContain("Claude Code");
    // The other sources stay, and an existing run keeps its harness's name.
    expect(isOffered("http")).toBe(true);
    expect(catalogEntry("claude_code").name).toBe("Claude Code");
  });

  it.each([
    "src=harness",
    "source=harness",
    "entry=claude_code",
    "src=harness&entry=claude_code",
  ])("a link with %s opens step 1", (query) => {
    expect(
      pickerFromParams(new URLSearchParams(`new_experiment=1&${query}`)),
    ).toMatchObject({ level: 1, card: null, entryId: null });
  });

  it("refuses a direct pick of the card or an entry", () => {
    const state = { level: 1, card: null, entryId: null };
    expect(pickCard(state, "harness")).toEqual(state);
    expect(pickEntry(state, "claude_code")).toEqual(state);
  });
});

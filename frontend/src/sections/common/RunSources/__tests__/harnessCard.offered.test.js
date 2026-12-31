// The Agent harness card is offered in step 1 and opens its harness list. A
// launch build opens Your code with the harness's agent.py, since nothing on
// the server starts a harness
// (futureagi/model_hub/services/harness_experiment_source.py); only the
// prototype opens a setup that adds one as a run.
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import {
  HELD_SOURCE_CARDS,
  cardUnavailableReason,
  entriesFor,
  isOffered,
  opensHarnessDoor,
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

  it("lists the harnesses behind it, each opening its setup in the prototype", () => {
    const ids = entriesFor("harness").map((e) => e.id);
    expect(ids).toEqual(
      expect.arrayContaining(["claude_code", "codex_cli", "gemini_cli"]),
    );
    ids.forEach((id) => {
      expect(isOffered(id), id).toBe(true);
      expect(opensLevel3(id), id).toBe(true);
      expect(opensHarnessDoor(id), id).toBe(false);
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
    "is listed in step 1 for %s, next to the cards that run",
    (kind) => {
      const ids = stepCardsFor(kind, null).cards.map((c) => c.id);
      expect(ids).toEqual(
        expect.arrayContaining([
          "prompt",
          "agent",
          "running",
          "harness",
          "voice",
        ]),
      );
    },
  );

  it("can be searched, suggested and counted", () => {
    expect(isOffered("claude_code")).toBe(true);
    expect(searchStepCards("claude code").map((h) => h.card)).toEqual([
      "harness",
    ]);
    expect(searchCatalog("codex").map((e) => e.id)).toEqual(["codex_cli"]);
    expect(stepWayNames()).toEqual(
      expect.arrayContaining(["Agent harness", "Claude Code"]),
    );
  });

  it("opens Your code for every harness, and for no other source", () => {
    entriesFor("harness").forEach(({ id }) => {
      expect(opensHarnessDoor(id), id).toBe(true);
      expect(opensLevel3(id), id).toBe(false);
      // Never a run of the experiment: the server would have to start it.
      const state = { level: 2, card: "harness", entryId: null };
      expect(pickEntry(state, id), id).toEqual(state);
    });
    expect(opensHarnessDoor("http")).toBe(false);
    expect(opensHarnessDoor("custom_python")).toBe(false);
  });

  it.each([
    "src=harness",
    "source=harness",
    "entry=claude_code",
    "src=harness&entry=claude_code",
  ])("a link with %s opens the harness list", (query) => {
    expect(
      pickerFromParams(new URLSearchParams(`new_experiment=1&${query}`)),
    ).toMatchObject({ level: 2, card: "harness", entryId: null });
  });
});

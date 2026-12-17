// Every run source the New experiment picker promised
// is listed: what the server runs can be picked (cut 3: HTTP endpoint when
// the server's report says so), and every source this release does not
// build is listed, greyed, with "Not available in this release", and is
// never offered, counted or opened. Your code (SDK / CLI) is listed after
// the offered cards and always opens a panel (the runner script while the
// futureagi-py command is not on PyPI), so it is counted. The Voice agent is
// an offered card that waits for the server's yes, like the Already running
// sources.
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  HELD_SOURCE_CARDS,
  STEP1_COPY,
  allEntries,
  cardUnavailableReason,
  cardsForKind,
  entriesFor,
  heldEntriesFor,
  isOffered,
  orderedCards,
  runSourceCard,
  searchCatalog,
  searchHeldEntries,
  searchStepCards,
  stepCard,
  stepCardsFor,
  stepWayCount,
  stepWayNames,
} from "../catalog";
import {
  FAILED_AVAILABILITY,
  LOADING_AVAILABILITY,
  availabilityOfReport,
  pickReason,
  runningCardReason,
} from "../runSourceAvailability";
import { cardOfKind, opensLevel3, pickerFromParams } from "../sourceModel";
import { FRAMEWORKS, HARNESSES } from "../catalogEntries";

const flags = vi.hoisted(() => ({ running: true }));
vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  isSurfaceShown: (id) => id !== "exp.new.runningSources" || flags.running,
}));

beforeEach(() => {
  flags.running = true;
});

const LINE = "Not available in this release";
const A2A_OFF = "A2A experiments are not built in this release.";
const MCP_OFF = "MCP tool experiments are not built in this release.";
const YES = { available: true, reason: null };
// What GET /api/capabilities/ answers in `experiment_run_sources` at cut 3.
const ready = () =>
  availabilityOfReport({
    workspace_id: "00000000-0000-4000-8000-000000000001",
    sources: {
      prompt: YES,
      agent: YES,
      http: YES,
      a2a: { available: false, reason: A2A_OFF },
      mcp_tool: { available: false, reason: MCP_OFF },
    },
  });
const REPORTS = [
  ["ready", ready()],
  ["loading", LOADING_AVAILABILITY],
  ["failed", FAILED_AVAILABILITY],
  ["not passed", undefined],
];
const ids = (list) => list.map((x) => x.id);
const HELD = ["code"];

describe("step 1 lists every promised way to run", () => {
  it.each([
    ["rows", ["prompt", "agent", "running", "harness", "voice"]],
    ["conversations", ["prompt", "agent", "running", "harness", "voice"]],
    ["scenarios", ["prompt", "agent", "running", "harness", "voice"]],
    ["task_suite", ["agent", "prompt", "running", "harness", "voice"]],
  ])(
    "%s: the offered cards with Agent harness and Voice agent last, then Your code (SDK / CLI)",
    (kind, offered) => {
      for (const [, a] of REPORTS)
        expect(ids(stepCardsFor(kind, null, a).cards)).toEqual([
          ...offered,
          ...HELD,
        ]);
    },
  );

  it("names the held cards, with their icons and what each one is", () => {
    expect(
      HELD_SOURCE_CARDS.map((c) => [c.id, c.kind, c.title, c.icon, c.line]),
    ).toEqual([
      [
        "code",
        "code",
        "Your code (SDK / CLI)",
        "solar:braces-linear",
        "Your Python or TypeScript agent, any framework.",
      ],
    ]);
  });

  it("offers Agent harness as a card of its own, with its icon and what it is", () => {
    const card = runSourceCard("harness");
    expect(card).toMatchObject({
      id: "harness",
      kind: "harness",
      title: "Agent harness",
      icon: "solar:programming-linear",
      line: "Claude Code, Codex CLI and more, with your tools.",
      tip: "Run a coding-agent CLI on every row, in your own environment.",
    });
    expect(HELD_SOURCE_CARDS.map((c) => c.id)).toEqual(["code"]);
    for (const [, a] of REPORTS) {
      expect(stepCard("harness", a)).toBe(card);
      expect(cardUnavailableReason(card, a)).toBeNull();
    }
  });

  it("names the frameworks behind Your code and the harnesses behind Agent harness", () => {
    const code = stepCard("code");
    expect(code.logoIds).toEqual([
      "langgraph",
      "crewai",
      "openai_agents",
      "llamaindex",
    ]);
    expect(code.more).toBe(FRAMEWORKS.length - 4);
    const harness = stepCard("harness");
    expect(harness.logoIds).toEqual([
      "claude_code",
      "codex_cli",
      "gemini_cli",
      "openhands",
    ]);
    expect(harness.more).toBe(HARNESSES.length - 4);
    expect(stepCard("voice")).toMatchObject({ logoIds: [], more: 0 });
  });

  it.each(REPORTS)(
    "offers Your code, which opens its runner panel (report %s)",
    (_, a) => {
      for (const id of HELD) {
        const card = stepCard(id, a);
        expect(card, id).toBe(HELD_SOURCE_CARDS.find((c) => c.id === id));
        expect(cardUnavailableReason(card, a), id).toBeNull();
      }
    },
  );

  it("keeps Prompt, Agent graph and Already running as cut 3 offers them", () => {
    const a = ready();
    for (const id of ["prompt", "agent", "running"])
      expect(cardUnavailableReason(runSourceCard(id, a), a), id).toBeNull();
    expect(runSourceCard("running", a)).toMatchObject({
      line: "An HTTP endpoint you host.",
      tip: "Call an HTTP endpoint per row.",
    });
    expect(stepCardsFor("rows", null, a).rec.card).toBe("prompt");
  });

  it.each(REPORTS)(
    "greys the Voice agent until the server says yes (report %s)",
    (_, a) => {
      const card = stepCard("voice", a);
      expect(card).toMatchObject({
        id: "voice",
        kind: "voice",
        title: "Voice agent",
        icon: "solar:phone-calling-linear",
        line: "Simulated callers talk to your agent.",
      });
      expect(card.held).toBeFalsy();
      expect(cardUnavailableReason(card, a)).toBe(
        "Not available in this deployment",
      );
    },
  );

  it("offers the Voice agent once the server runs it", () => {
    const a = availabilityOfReport({
      workspace_id: "00000000-0000-4000-8000-000000000001",
      sources: { prompt: YES, agent: YES, http: YES, voice: YES },
    });
    const card = runSourceCard("voice", a);
    expect(cardUnavailableReason(card, a)).toBeNull();
    expect(stepWayCount(a)).toBe(15);
    expect(stepWayNames(a)).toEqual([
      "Prompt",
      "Agent",
      "Agent harness",
      "Voice agent",
      "HTTP endpoint",
      "Upload results",
      ...HARNESSES.map((h) => h.name),
      "Your code (SDK / CLI)",
    ]);
    expect(stepCardsFor("rows", null, a).rec.card).toBe("prompt");
  });

  it("never prints a runner command on a held card", () => {
    expect(JSON.stringify(HELD_SOURCE_CARDS)).not.toMatch(/futureagi|\brun\b/i);
    HELD_SOURCE_CARDS.forEach((card) =>
      expect(card.tip, card.id).toBeUndefined(),
    );
  });
});

describe("Your code is found by search and counted, never a catalog", () => {
  it.each([
    ["sdk", "code"],
    ["SDK", "code"],
    ["cli", "code"],
    ["python", "code"],
    ["typescript", "code"],
    ["your code", "code"],
    ["harness", "harness"],
    ["claude code", "harness"],
    ["codex", "harness"],
    ["voice", "voice"],
    ["phone", "voice"],
  ])("%s finds %s", (q, id) => {
    expect(searchStepCards(q, {}, ready()).map((h) => h.card)).toContain(id);
  });

  it("lists offered hits before held ones", () => {
    // Agent graph (title), Agent harness (title), Already running
    // (`my agent`) and Voice agent (title) are all offered; no held card
    // names an agent.
    expect(searchStepCards("agent", {}, ready()).map((h) => h.card)).toEqual([
      "agent",
      "harness",
      "running",
      "voice",
    ]);
  });

  it("leaves the searches that name an offered card as they were", () => {
    const a = ready();
    expect(searchStepCards("endpoint", {}, a)).toEqual([
      { card: "running", why: null },
    ]);
    expect(searchStepCards("graph", {}, a)).toEqual([
      { card: "agent", why: null },
    ]);
    expect(searchStepCards("prompt", {}, a)).toEqual([
      { card: "prompt", why: null },
    ]);
  });

  it("counts and suggests only what can be picked", () => {
    const a = ready();
    const harnesses = HARNESSES.map((h) => h.name);
    expect(stepWayCount(a)).toBe(14);
    expect(stepWayNames(a)).toEqual([
      "Prompt",
      "Agent",
      "Agent harness",
      "HTTP endpoint",
      "Upload results",
      ...harnesses,
      "Your code (SDK / CLI)",
    ]);
    expect(STEP1_COPY.searchPlaceholder(stepWayCount(a), a)).toBe(
      "Search 14 ways to run, prompts, graphs, models",
    );
    expect(ids(cardsForKind("rows", a))).toEqual([
      "prompt",
      "agent",
      "running",
      "harness",
      "voice",
    ]);
    expect(ids(orderedCards("rows", null, a))).toEqual([
      "prompt",
      "agent",
      "running",
      "harness",
      "voice",
    ]);
  });

  it.each(HELD)("opens no %s card from a lookup, key or link", (id) => {
    expect(runSourceCard(id)).toBeNull();
    expect(runSourceCard(id, ready())).toBeNull();
    expect(cardOfKind(id)).toBeNull();
    expect(pickerFromParams({ src: id })).toMatchObject({
      level: 1,
      card: null,
    });
    expect(pickerFromParams({ new_experiment: "1", source: id })).toMatchObject(
      { level: 1, card: null, entryId: null },
    );
  });
});

describe("Agent harness is opened by a lookup, key or link", () => {
  it("opens from the card lookup, a kind and the picker params", () => {
    expect(runSourceCard("harness")).toMatchObject({ id: "harness" });
    expect(runSourceCard("harness", ready())).toMatchObject({ id: "harness" });
    expect(cardOfKind("harness")).toBe("harness");
    expect(pickerFromParams({ src: "harness" })).toMatchObject({
      card: "harness",
    });
  });
});

describe("Already running offers both Upload results and Traces I already have", () => {
  it("lists no held running entries behind the card", () => {
    expect(heldEntriesFor("running")).toEqual([]);
    expect(heldEntriesFor("prompt")).toEqual([]);
    expect(heldEntriesFor("agent")).toEqual([]);
  });

  it("finds Upload results in offered catalog search, not held search", () => {
    expect(searchHeldEntries("traces")).toEqual([]);
    expect(searchHeldEntries("Upload")).toEqual([]);
    expect(ids(searchCatalog("Upload"))).toEqual(["upload"]);
    expect(searchHeldEntries("zzqx")).toEqual([]);
    expect(searchHeldEntries("  ")).toEqual([]);
  });

  it("offers Upload results as a direct card source", () => {
    const a = ready();
    expect(isOffered("upload")).toBe(true);
    expect(opensLevel3("upload")).toBe(false);
    expect(ids(searchCatalog("upload"))).toEqual(["upload"]);
    expect(ids(searchCatalog("upload", a))).toEqual(["upload"]);
    const harnessIds = HARNESSES.map((h) => h.id);
    expect(ids(allEntries())).toEqual([
      "http",
      "a2a",
      "mcp_tool",
      "traces",
      "upload",
      ...harnessIds,
    ]);
    expect(ids(entriesFor("running"))).toEqual([
      "http",
      "a2a",
      "mcp_tool",
      "traces",
      "upload",
    ]);
    expect(ids(entriesFor("harness"))).toEqual(harnessIds);
    expect(ids(entriesFor("running", a))).toEqual(["http", "upload"]);
  });

  it("keeps HTTP as the server reports it, and A2A and MCP with the server's reason", () => {
    const a = ready();
    expect(pickReason("http", a)).toBeNull();
    expect(pickReason("a2a", a)).toBe(A2A_OFF);
    expect(pickReason("mcp_tool", a)).toBe(MCP_OFF);
  });
});

describe("A2A and MCP say 'Not available in this release' until the server answers", () => {
  it.each([
    ["loading", LOADING_AVAILABILITY],
    ["failed", FAILED_AVAILABILITY],
    ["not passed", undefined],
  ])("report %s", (_, a) => {
    expect(pickReason("a2a", a)).toBe(LINE);
    expect(pickReason("mcp_tool", a)).toBe(LINE);
    // The endpoint is in this release; the card behind it waits for the
    // server with cut 3's words.
    expect(pickReason("http", a)).toBe("Not available in this deployment");
    expect(runningCardReason(a)).toBe("Not available in this deployment");
  });
});

describe("the held options follow the Already running launch gate", () => {
  it("a build that hides Already running hides them with it, and keeps Agent harness", () => {
    flags.running = false;
    expect(ids(stepCardsFor("rows").cards)).toEqual([
      "prompt",
      "agent",
      "harness",
    ]);
    expect(stepCard("code")).toBeNull();
    expect(searchStepCards("voice")).toEqual([]);
    expect(searchStepCards("sdk")).toEqual([]);
    expect(heldEntriesFor("running")).toEqual([]);
    expect(searchHeldEntries("traces")).toEqual([]);
  });
});

import { describe, expect, it } from "vitest";
import { hubUnitMeta, unitMeta } from "../instantEvalUnits";
import {
  HUB_RUN_READS,
  PROJECT_KINDS,
  readOption,
} from "../instantEvalPayloads";
import {
  EXAMPLES,
  KIND_EXAMPLES,
  examplesFor,
  exampleProblemAnswer,
  presetLabels,
} from "../page/askExamples";

// The Insights hub words Ask for the project's own unit, as the design does:
// an agent's runs, a voice project's calls, a chat project's sessions.

describe("the hub's words for a project's units", () => {
  it("names an agent's traces runs and a voice project's calls", () => {
    expect(hubUnitMeta("traces", "run")).toMatchObject({
      key: "traces",
      noun: "run",
      plural: "runs",
    });
    expect(hubUnitMeta("traces", "call").plural).toBe("calls");
    // Sessions, spans and a chat project's traces keep their own words.
    expect(hubUnitMeta("sessions", "run")).toBe(unitMeta("sessions"));
    expect(hubUnitMeta("spans", "run")).toBe(unitMeta("spans"));
    expect(hubUnitMeta("traces", "session")).toBe(unitMeta("traces"));
  });

  it("offers an agent and a voice project examples of their own", () => {
    expect(examplesFor("traces", "run")).toBe(KIND_EXAMPLES.run);
    expect(examplesFor("traces", "run")[0].question).toBe(
      "Did the agent finish the task it was given?",
    );
    expect(examplesFor("traces", "call")[0].question).toBe(
      "Did the agent confirm the date back to the caller?",
    );
    expect(examplesFor("sessions", "run")).toBe(EXAMPLES.sessions);
    expect(examplesFor("traces", null)).toBe(EXAMPLES.traces);
    // The Categories presets are the design's, per kind of project.
    expect(presetLabels("traces", "run")).toEqual([
      "Fix or debug",
      "New feature",
      "Refactor",
      "Tests",
      "Something else",
    ]);
    expect(presetLabels("traces", "call")).toEqual([
      "Appointments",
      "Prescriptions",
      "Billing and insurance",
      "Clinic info",
      "Something else",
    ]);
    // An example asked as offered still names its problem answer.
    expect(
      exampleProblemAnswer(
        ["Did the agent finish the task it was given?"],
        ["Yes", "No"],
      ),
    ).toBe("No");
  });

  it("words what Jev reads as the design names it", () => {
    const hub = (unit, reads, word, kind) =>
      readOption(unit, reads, kind, word).label;
    expect(hub("sessions", "transcript", "session")).toBe("Only the messages");
    expect(hub("traces", "trace_tree", "run")).toBe(
      "The whole run (trace tree)",
    );
    expect(hub("traces", "input_output", "run")).toBe(
      "Only the task and the final answer",
    );
    expect(HUB_RUN_READS[0]).toBe("trace_tree");
    // A voice project's calls in the hub: the whole call first.
    expect(hub("traces", "trace_tree", "call", PROJECT_KINDS.VOICE)).toBe(
      "The whole call",
    );
    expect(hub("traces", "input_output", "call", PROJECT_KINDS.VOICE)).toBe(
      "The call's input and output",
    );
    // Outside the hub, and a voice project's sessions, keep their words.
    expect(hub("traces", "trace_tree", undefined, PROJECT_KINDS.VOICE)).toBe(
      "The call's steps",
    );
    expect(hub("sessions", "transcript")).toBe("The conversation only");
    expect(hub("sessions", "transcript", "call", PROJECT_KINDS.VOICE)).toBe(
      "The transcript only",
    );
    expect(hub("spans", "input_output", "run")).toBe("Span input and output");
  });
});

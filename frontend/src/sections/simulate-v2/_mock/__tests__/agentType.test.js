import { describe, expect, it } from "vitest";
import {
  agentTypeOf,
  applyScratchAnswer,
  typeQuestionOf,
} from "../scratchDesign";

describe("agentTypeOf", () => {
  it("proposes voice from callers and says why", () => {
    expect(agentTypeOf("Callers phone in about late orders")).toEqual({
      surface: "voice",
      because: 'you wrote "callers"',
    });
  });

  it("does not read 'calls the API' as voice", () => {
    expect(agentTypeOf("The agent calls the refund API").surface).toBe(null);
  });

  it("asks for an event-driven description", () => {
    const g = agentTypeOf(
      "A new GitHub issue is opened. The agent reads the body, checks the linked repo for context, and triages it.",
    );
    expect(g.surface).toBe(null);
    expect(typeQuestionOf(g).options.map((o) => o.label)).toEqual([
      "Chat",
      "Voice call",
      "Coding agent",
      "Browser agent",
    ]);
  });

  it("asks when cues disagree", () => {
    const g = agentTypeOf("Customers chat or phone the hotline");
    expect(g.surface).toBe(null);
    expect(typeQuestionOf(g).why).toMatch(/both voice call and chat/);
  });

  it("reads call recordings as voice", () => {
    expect(agentTypeOf("", [{ name: "calls.mp3" }]).surface).toBe("voice");
  });

  it("an answer sets the type", () => {
    const q = typeQuestionOf({ surface: null, seen: [] });
    expect(
      applyScratchAnswer({ rules: [], actors: [] }, q, { pick: 2 }).surface,
    ).toBe("cli");
  });
});

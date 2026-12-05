import { describe, expect, it } from "vitest";

import { routeFor, routeInUse, skippedOnWholeAgent } from "../rlRoute";
import type { RlScenario } from "../rlTypes";

const agent = { id: "agent-1", name: "Dispute bot", active_version: "v3" };

// One case per row of plan v2's step 1 table.
describe("routeFor", () => {
  it("a ready-made or from-scratch world with no agent: whole agent, recommended; model only refused", () => {
    const fit = routeFor({ id: "e", surface: "chat", testSubject: null });
    expect(fit).toMatchObject({ kind: "practice_world", wholeAgent: "yes", modelOnly: "no", recommended: "whole_agent" });
    expect(fit.refusal.model_only).toBe("policy_agent_not_source");
    expect(fit.note).toBe("This is a practice world. Bring your own agent.");
  });

  it.each(["github", "archive"])("an agent from code (%s): model only, recommended; whole agent refused, copy offered", (kind) => {
    const fit = routeFor({ id: "e", surface: "chat", testSubject: agent, source: { kind } });
    expect(fit).toMatchObject({ kind: "agent_from_code", wholeAgent: "no", modelOnly: "yes", recommended: "model_only", offerCopy: true });
    expect(fit.refusal.whole_agent).toBe("environment_not_stageable");
  });

  it.each([
    [{ kind: "provider" }, "vapi"],
    [{ kind: "remote" }, null],
  ])("a voice agent (%o) is refused both ways", (source, connector) => {
    const fit = routeFor({ id: "e", surface: "voice", testSubject: agent, source, connector });
    expect(fit).toMatchObject({ kind: "voice", wholeAgent: "no", modelOnly: "no", recommended: null });
    expect(fit.refusal).toEqual({ whole_agent: "environment_not_chat", model_only: "policy_agent_not_chat" });
  });

  it("a chat agent reached over HTTP: whole agent unknown until the key check; model only refused", () => {
    const fit = routeFor({ id: "e", surface: "chat", testSubject: agent, source: { kind: "remote" }, connector: "endpoint" });
    expect(fit).toMatchObject({ kind: "agent_over_http", wholeAgent: "unknown", modelOnly: "no", offerCopy: true });
    expect(fit.refusal.model_only).toBe("policy_agent_not_source");
  });

  it.each(["mcp", "sandbox"])("a %s tools world: whole agent checked at the key; model only refused", (kind) => {
    const fit = routeFor({ id: "e", surface: "chat", testSubject: null, source: { kind } });
    expect(fit).toMatchObject({ kind: "tools_world", wholeAgent: "unknown", modelOnly: "no" });
    expect(fit.note).toBe("Checked when you make a key in step 5.");
  });

  it("an agent whose source nothing names claims nothing", () => {
    const fit = routeFor({ id: "e", surface: "chat", testSubject: agent });
    expect(fit).toMatchObject({ kind: "agent_unknown", wholeAgent: "unknown", modelOnly: "unknown", recommended: null });
  });

  it("uses the picked way only when it can work", () => {
    const world = routeFor({ id: "e", surface: "chat", testSubject: null });
    expect(routeInUse(world, "model_only")).toBe("whole_agent");
    const code = routeFor({ id: "e", surface: "chat", testSubject: agent, source: { kind: "github" } });
    expect(routeInUse(code, null)).toBe("model_only");
  });

  it("counts scenarios with extra people, skipped on the whole-agent way", () => {
    const s = (usesActors: boolean) => ({ usesActors }) as RlScenario;
    expect(skippedOnWholeAgent([s(true), s(false), s(true)])).toBe(2);
  });
});

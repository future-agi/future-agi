import { describe, expect, it, vi } from "vitest";
import {
  HELD_SOURCE_CARDS,
  cardUnavailableReason,
  runSourceCard,
  stepCard,
} from "../catalog";
import {
  RUN_SOURCE_KINDS,
  availabilityOfReport,
  sourceAvailable,
} from "../runSourceAvailability";

vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  isSurfaceShown: () => true,
}));

const WORKSPACE = "00000000-0000-4000-8000-000000000001";
const report = (voice) =>
  availabilityOfReport({
    workspace_id: WORKSPACE,
    sources: {
      prompt: { available: true, reason: null },
      agent: { available: true, reason: null },
      http: { available: true, reason: null },
      a2a: { available: true, reason: null },
      mcp_tool: { available: false, reason: "not built" },
      voice,
    },
  });

describe("the Voice agent card", () => {
  it("is no longer a held card", () => {
    expect(HELD_SOURCE_CARDS.map((card) => card.id)).not.toContain("voice");
  });

  it("is a run source kind the server reports on", () => {
    expect(RUN_SOURCE_KINDS).toContain("voice");
    expect(sourceAvailable("voice", report({ available: true }))).toBe(true);
    expect(sourceAvailable("voice", report({ available: false }))).toBe(false);
  });

  it("is offered when the server can run it", () => {
    const availability = report({ available: true, reason: null });
    const card = runSourceCard("voice", availability);
    expect(card).toMatchObject({ id: "voice", kind: "voice" });
    expect(card.held).toBeFalsy();
    expect(stepCard("voice", availability)).toMatchObject({ id: "voice" });
    expect(cardUnavailableReason(card, availability)).toBeNull();
  });

  it("shows the server's reason when it cannot run it", () => {
    const availability = report({
      available: false,
      reason: "Voice agent experiments are unavailable on this server.",
    });
    const card = stepCard("voice", availability);
    expect(card).toMatchObject({ id: "voice" });
    expect(cardUnavailableReason(card, availability)).toBe(
      "Voice agent experiments are unavailable on this server.",
    );
  });
});

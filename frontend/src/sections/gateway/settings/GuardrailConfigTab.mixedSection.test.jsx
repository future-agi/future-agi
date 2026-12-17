// A section with the guardrail-policy sync's checks list and rules beside it:
// the Org Config editor's Guardrails tab drafts the list only, so its saves
// leave the rules beside the list as stored.
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import GuardrailConfigTab from "./GuardrailConfigTab";
import { buildConfigPatch, guardrailsForSave } from "../hooks/useConfigPatch";

vi.mock("src/utils/logger", () => ({ logger: { warn: vi.fn() } }));

const role = vi.hoisted(() => ({ orgLevel: 8 }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => role,
}));

const SAVED = {
  checks: [
    {
      name: "pii-detector",
      enabled: true,
      action: "block",
      threshold: 0.6,
      config: {},
      _policy: "policy-pii",
    },
  ],
  rules: [
    {
      name: "lakera-guard",
      stage: "pre",
      mode: "sync",
      action: "warn",
      threshold: 0.7,
      enabled: true,
      config: { provider: "lakera", api_key: "__encrypted__" },
      _policy: "policy-1",
    },
    {
      name: "input-validation",
      enabled: true,
      action: "block",
      config: { deny_regex: ["bad"] },
    },
  ],
};

describe("Guardrails tab save on a checks list with rules beside it", () => {
  it("keeps every rule beside the list when another setting is saved", () => {
    const onChange = vi.fn();
    render(
      <GuardrailConfigTab
        guardrails={SAVED}
        saved={SAVED}
        onChange={onChange}
        nodePipeline={{ enabled: true, fail_open: true }}
      />,
    );
    fireEvent.change(screen.getByLabelText("Timeout (ms)"), {
      target: { value: "3000" },
    });
    const toSave = guardrailsForSave(onChange.mock.lastCall[0], SAVED);
    expect(toSave.rules).toEqual(SAVED.rules);
    expect(toSave.checks).toEqual(SAVED.checks);
    // The update-config body the Org Config editor sends for this draft.
    const body = buildConfigPatch(
      { guardrails: SAVED },
      { guardrails: toSave },
      ["guardrails"],
    );
    expect(body.guardrails).toMatchObject({ timeout_ms: 3000 });
    if ("rules" in body.guardrails) {
      expect(body.guardrails.rules).toEqual(SAVED.rules);
    }
  });
});

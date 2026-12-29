import { describe, expect, it } from "vitest";

import { guardrailsForSave } from "../../../hooks/useConfigPatch";
import { normalizeGuardrails, rulesBesideChecksList } from "../rule-model";

describe("normalizeGuardrails with rules", () => {
  it("shows the last of the rules sharing a catalog name, the one an edit changes", () => {
    const saved = {
      rules: [
        { name: "pii-detector", enabled: true, threshold: 0.4 },
        {
          name: "pii-detection",
          enabled: false,
          threshold: null,
          config: { keep: " raw " },
        },
      ],
    };
    const { checks } = normalizeGuardrails(saved);
    expect(checks["pii-detection"]).toEqual(
      expect.objectContaining({
        enabled: false,
        confidence_threshold: 0,
        config: { keep: " raw " },
        _originalName: "pii-detection",
      }),
    );
  });

  it("shows a checks-list entry over a rule of its catalog name, and a rule beside the list", () => {
    const saved = {
      checks: [
        {
          name: "pii-detector",
          enabled: true,
          threshold: 0.6,
          _policy: "policy-pii",
        },
      ],
      rules: [
        { name: "pii-detection", enabled: false },
        { name: "lakera-guard", enabled: true },
      ],
    };
    const { checks } = normalizeGuardrails(saved);
    expect(checks["pii-detection"]).toEqual(
      expect.objectContaining({ enabled: true, _policy: "policy-pii" }),
    );
    expect(checks["lakera-guard"]).toEqual(
      expect.objectContaining({ enabled: true, _originalName: "lakera-guard" }),
    );
    expect([...rulesBesideChecksList(saved)]).toEqual(["lakera-guard"]);
  });
});

describe("guardrailsForSave on a checks list with rules beside it", () => {
  const saved = {
    checks: [
      {
        name: "pii-detector",
        enabled: true,
        threshold: 0.6,
        config: {},
        _policy: "policy-pii",
      },
    ],
    rules: [
      { name: "pii-detection", enabled: false },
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
    ],
  };

  it("edits a rule beside the list in its rules entry and leaves the list and shadowed rules as stored", () => {
    const normalized = normalizeGuardrails(saved);
    const draft = {
      ...normalized,
      checks: {
        ...normalized.checks,
        "lakera-guard": {
          ...normalized.checks["lakera-guard"],
          enabled: false,
        },
      },
    };
    const after = guardrailsForSave(draft, saved);
    expect(after.checks).toEqual(saved.checks);
    expect(after.rules).toEqual([
      saved.rules[0],
      { ...saved.rules[1], enabled: false },
    ]);
  });

  // The Org Config editor's Guardrails tab drafts the list only; a rule beside
  // the list is removed with DELETE update-guardrail, never by a section save.
  it("keeps a rule beside the list that the draft leaves out", () => {
    const normalized = normalizeGuardrails(saved);
    const { "lakera-guard": left, ...listOnly } = normalized.checks;
    expect(left).toBeDefined();
    const draft = {
      ...normalized,
      checks: {
        ...listOnly,
        "pii-detection": { ...listOnly["pii-detection"], enabled: false },
      },
    };
    const after = guardrailsForSave(draft, saved);
    expect(after.checks).toEqual([{ ...saved.checks[0], enabled: false }]);
    expect(after.rules).toEqual(saved.rules);
  });

  it("drops the rules the list shadowed when the list is emptied", () => {
    const normalized = normalizeGuardrails(saved);
    const { "pii-detection": gone, ...beside } = normalized.checks;
    expect(gone).toBeDefined();
    const after = guardrailsForSave({ ...normalized, checks: beside }, saved);
    expect(after.checks).toEqual([]);
    expect(after.rules).toEqual([saved.rules[1]]);
  });
});

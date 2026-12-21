import React from "react";
import { describe, it, expect, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  userEvent,
} from "src/utils/test-utils";

import GuardrailCheckDialog from "./GuardrailCheckDialog";
import { GUARDRAIL_CHECKS, MASK_ACTION_WARNING } from "./guardrailChecks";

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));

vi.mock("src/utils/logger", () => ({
  logger: { warn: vi.fn() },
}));

// The Future AGI Eval dialog loads its Protect templates on open.
vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn().mockResolvedValue({
      data: { result: [{ id: "1", name: "Toxicity" }] },
    }),
  },
  endpoints: { gateway: { protectTemplates: "/protect-templates/" } },
}));

const noop = () => {};

const renderDialog = (props = {}) =>
  render(
    <GuardrailCheckDialog
      open
      onClose={noop}
      onSave={noop}
      checkName="presidio-pii"
      initialData={null}
      providerMeta={null}
      {...props}
    />,
  );

describe("GuardrailCheckDialog title", () => {
  // The slug cannot be title-cased into the right name. Two ways it breaks:
  // acronyms ("presidio-pii" -> "Presidio Pii") and vendor names that simply
  // differ from the slug ("bedrock-guardrails" is "AWS Bedrock Guardrails").
  // 15 of the 28 checks were affected, so the title must come from the label.
  it.each([
    ["presidio-pii", "Presidio PII"],
    ["pii-detection", "PII Detection"],
    ["mcp-security", "MCP Security"],
    ["crowdstrike-aidr", "CrowdStrike AIDR"],
    ["bedrock-guardrails", "AWS Bedrock Guardrails"],
    ["enkrypt-guard", "Enkrypt AI"],
  ])("uses the provider label for %s", (checkName, label) => {
    renderDialog({ checkName, providerMeta: { label } });

    expect(screen.getByText(`Configure: ${label}`)).toBeInTheDocument();
  });

  it("does not title-case the slug when a label is available", () => {
    renderDialog({
      checkName: "presidio-pii",
      providerMeta: { label: "Presidio PII" },
    });

    expect(screen.queryByText("Configure: Presidio Pii")).toBeNull();
  });

  it("falls back to the slug when the dialog opens without provider meta", () => {
    renderDialog({ checkName: "keyword-blocklist", providerMeta: null });

    expect(
      screen.getByText("Configure: Keyword Blocklist"),
    ).toBeInTheDocument();
  });
});

describe("GuardrailCheckDialog action", () => {
  const pii = {
    checkName: "pii-detection",
    providerMeta: { label: "PII Detection" },
  };
  const savedMask = {
    enabled: true,
    action: "mask",
    confidence_threshold: 0.6,
    config: { remediation: "mask" },
  };
  const actionSelect = () => screen.getByRole("combobox", { name: "Action" });

  it("offers Block, Redact, Warn and Log, not Mask, for a new rule", async () => {
    renderDialog(pii);

    expect(actionSelect()).toHaveTextContent("Block");
    await userEvent.click(actionSelect());
    expect(
      screen.getAllByRole("option").map((option) => option.textContent),
    ).toEqual(["Block", "Redact", "Warn", "Log"]);
    expect(screen.queryByText(MASK_ACTION_WARNING)).toBeNull();
  });

  it("does not offer Redact on a check that cannot redact", async () => {
    renderDialog({
      checkName: "prompt-injection",
      providerMeta: { label: "Prompt Injection" },
    });

    await userEvent.click(actionSelect());
    expect(
      screen.getAllByRole("option").map((option) => option.textContent),
    ).toEqual(["Block", "Warn", "Log"]);
  });

  it("shows a saved Mask with the warning and keeps it on an unrelated save", async () => {
    const onSave = vi.fn();
    renderDialog({ ...pii, onSave, initialData: savedMask });

    expect(actionSelect()).toHaveTextContent("Mask");

    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(onSave).toHaveBeenCalledWith(
      "pii-detection",
      expect.objectContaining({
        enabled: true,
        action: "mask",
        confidence_threshold: 0.6,
      }),
    );
  });

  it("drops the warning once a supported action is chosen", async () => {
    const onSave = vi.fn();
    renderDialog({ ...pii, onSave, initialData: savedMask });

    await userEvent.click(actionSelect());
    await userEvent.click(screen.getByRole("option", { name: "Log" }));
    expect(screen.queryByText(MASK_ACTION_WARNING)).toBeNull();

    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(onSave).toHaveBeenCalledWith(
      "pii-detection",
      expect.objectContaining({ action: "log" }),
    );
  });

  it("in a policy, saves an updated action when changed", async () => {
    const onSave = vi.fn();
    renderDialog({
      ...pii,
      onSave,
      initialData: savedMask,
      selectedPolicyEditor: true,
    });
    expect(
      screen.getByText(
        /Policies accept Block, Redact, Warn or Log; choose one to save/,
      ),
    ).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(onSave).not.toHaveBeenCalled();

    await userEvent.click(actionSelect());
    await userEvent.click(screen.getByRole("option", { name: "Warn" }));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(onSave).toHaveBeenCalledTimes(1);
    expect(onSave.mock.calls[0][1]).toMatchObject({
      action: "warn",
      confidence_threshold: 0.6,
      config: { remediation: "mask" },
    });
  });

  it("preserves config.remediation across action edits and disabled-check saves", async () => {
    const onSave = vi.fn();
    renderDialog({
      ...pii,
      onSave,
      selectedPolicyEditor: true,
      initialData: {
        enabled: false,
        action: "block",
        confidence_threshold: 0.8,
        config: { remediation: "redact" },
      },
    });

    await userEvent.click(actionSelect());
    await userEvent.click(screen.getByRole("option", { name: "Warn" }));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(onSave).toHaveBeenCalledTimes(1);
    expect(onSave.mock.calls[0][1]).toMatchObject({
      enabled: false,
      action: "warn",
      config: { remediation: "redact" },
    });
  });

  it("preserves config.remediation on org/provider saves with the real PII field meta", async () => {
    const onSave = vi.fn();
    const realPiiMeta = GUARDRAIL_CHECKS.find((c) => c.name === "pii-detection");
    renderDialog({
      checkName: "pii-detection",
      providerMeta: realPiiMeta,
      onSave,
      initialData: {
        enabled: false,
        action: "block",
        confidence_threshold: 0.8,
        config: { remediation: "redact" },
      },
    });

    const remediationSelect = screen.getByRole("combobox", {
      name: "PII Remediation",
    });
    expect(remediationSelect).toHaveTextContent(/Redact/);

    await userEvent.click(actionSelect());
    await userEvent.click(screen.getByRole("option", { name: "Warn" }));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(onSave).toHaveBeenCalledTimes(1);
    expect(onSave.mock.calls[0][1]).toMatchObject({
      enabled: false,
      action: "warn",
      config: { remediation: "redact" },
    });
  });
});

describe("GuardrailCheckDialog aliases", () => {
  it("keeps saved values named like Object.prototype members as they are", () => {
    const onSave = vi.fn();
    renderDialog({
      checkName: "lakera-guard",
      providerMeta: {
        label: "Lakera Guard",
        fields: [
          {
            key: "categories",
            label: "Categories",
            type: "multiselect",
            options: ["prompt_attack", "constructor", "toString"],
            aliases: { jailbreak: "prompt_attack" },
          },
        ],
      },
      initialData: {
        enabled: true,
        action: "block",
        config: { categories: ["jailbreak", "constructor", "toString"] },
      },
      onSave,
    });

    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(onSave.mock.calls[0][1].config.categories).toEqual([
      "prompt_attack",
      "constructor",
      "toString",
    ]);
  });
});

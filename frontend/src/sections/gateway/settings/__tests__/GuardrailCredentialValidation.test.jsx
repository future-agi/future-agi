import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";

import {
  enabledChecksMissingCredentials,
  missingRequiredFieldErrors,
} from "../../guardrails/catalog";
import GuardrailCheckDialog from "../GuardrailCheckDialog";
import GuardrailConfigTab, {
  MODEL_GUARDRAIL_CHECKS,
} from "../GuardrailConfigTab";

vi.mock("src/utils/logger", () => ({
  logger: { warn: vi.fn() },
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn().mockResolvedValue({
      data: { result: [{ evalId: "tpl-1", name: "Default Template" }] },
    }),
  },
  endpoints: {
    gateway: {
      protectTemplates: "/agentcc/gateways/default/protect-templates/",
    },
  },
}));

vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true, disabledReason: null }),
}));

const metaFor = (name) => MODEL_GUARDRAIL_CHECKS.find((m) => m.name === name);

describe("AI-powered guardrail credential validation", () => {
  it("blocks saving enabled Future AGI Eval with missing Secret key and shows inline error", () => {
    const onSave = vi.fn();
    const onClose = vi.fn();
    render(
      <GuardrailCheckDialog
        open
        onClose={onClose}
        checkName="futureagi-eval"
        providerMeta={metaFor("futureagi-eval")}
        initialData={{
          enabled: true,
          action: "block",
          config: { eval_ids: ["tpl-1"], api_key: "fi-key-123" },
        }}
        onSave={onSave}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(onSave).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
    expect(
      screen.getByText("Secret key is required to enable this check."),
    ).toBeInTheDocument();
  });

  it("allows saving enabled Future AGI Eval when credentials were previously saved without re-entry", () => {
    const onSave = vi.fn();
    const onClose = vi.fn();
    render(
      <GuardrailCheckDialog
        open
        onClose={onClose}
        checkName="futureagi-eval"
        providerMeta={metaFor("futureagi-eval")}
        initialData={{
          enabled: true,
          action: "block",
          config: {
            eval_ids: ["tpl-1"],
            api_key: "__encrypted__",
            secret_key: "__encrypted__",
          },
        }}
        onSave={onSave}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(onSave).toHaveBeenCalledWith(
      "futureagi-eval",
      expect.objectContaining({
        enabled: true,
        config: expect.objectContaining({
          eval_ids: ["tpl-1"],
          api_key: "__encrypted__",
          secret_key: "__encrypted__",
        }),
      }),
    );
    expect(onClose).toHaveBeenCalled();
  });

  it("preserves previously saved CrowdStrike client credentials without re-entry and blocks partial edits", () => {
    const onSave = vi.fn();
    const onClose = vi.fn();
    render(
      <GuardrailCheckDialog
        open
        onClose={onClose}
        checkName="crowdstrike-aidr"
        providerMeta={metaFor("crowdstrike-aidr")}
        initialData={{
          enabled: true,
          action: "block",
          config: {
            client_id: "__encrypted__",
            client_secret: "",
          },
        }}
        onSave={onSave}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(onSave).not.toHaveBeenCalled();
    expect(
      screen.getByText("Client secret is required to enable this check."),
    ).toBeInTheDocument();
  });

  it("allows saving a disabled check even when required credentials are empty", () => {
    const onSave = vi.fn();
    const onClose = vi.fn();
    render(
      <GuardrailCheckDialog
        open
        onClose={onClose}
        checkName="futureagi-eval"
        providerMeta={metaFor("futureagi-eval")}
        initialData={{
          enabled: false,
          action: "block",
          config: { eval_ids: ["tpl-1"], api_key: "fi-key-123" },
        }}
        onSave={onSave}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(onSave).toHaveBeenCalled();
    expect(onClose).toHaveBeenCalled();
  });

  it("flags enabled AI checks missing required credentials in GuardrailConfigTab and catalog helper", () => {
    const guardrails = {
      checks: {
        "futureagi-eval": {
          enabled: true,
          config: { eval_ids: ["tpl-1"], api_key: "fi-key-123" },
        },
        "pangea-guard": {
          enabled: true,
          config: { domain: "aws.us.pangea.cloud" },
        },
        "lakera-guard": {
          enabled: false,
          config: {},
        },
      },
    };

    const missing = enabledChecksMissingCredentials(
      guardrails,
      MODEL_GUARDRAIL_CHECKS,
    );
    expect(missing).toEqual([
      {
        name: "futureagi-eval",
        label: "Future AGI Eval",
        missingLabels: ["Secret key"],
      },
      {
        name: "pangea-guard",
        label: "Pangea AI Guard",
        missingLabels: ["Pangea token"],
      },
    ]);

    expect(
      missingRequiredFieldErrors(metaFor("bedrock-guardrails"), {
        guardrail_id: "gr-1",
        access_key: "ak-1",
      }),
    ).toEqual({
      secret_key: "Secret key is required to enable this check.",
    });

    render(<GuardrailConfigTab guardrails={guardrails} onChange={vi.fn()} />);
    expect(
      screen.getByTestId("partner-needs-setup-futureagi-eval"),
    ).toHaveTextContent(
      "Missing required credentials — configure or disable before saving",
    );
  });

  it("allows enabled Future AGI Eval with only eval_ids when base_url is empty (inherits platform key)", () => {
    const guardrails = {
      checks: {
        "futureagi-eval": {
          enabled: true,
          config: { eval_ids: ["76"] },
        },
      },
    };

    expect(
      enabledChecksMissingCredentials(guardrails, MODEL_GUARDRAIL_CHECKS),
    ).toEqual([]);
    expect(
      missingRequiredFieldErrors(metaFor("futureagi-eval"), {
        eval_ids: ["76"],
      }),
    ).toEqual({});

    render(<GuardrailConfigTab guardrails={guardrails} onChange={vi.fn()} />);
    expect(
      screen.queryByTestId("partner-needs-setup-futureagi-eval"),
    ).not.toBeInTheDocument();

    const onSave = vi.fn();
    const onClose = vi.fn();
    render(
      <GuardrailCheckDialog
        open
        onClose={onClose}
        checkName="futureagi-eval"
        providerMeta={metaFor("futureagi-eval")}
        initialData={{
          enabled: true,
          action: "block",
          config: { eval_ids: ["76"] },
        }}
        onSave={onSave}
      />,
    );

    const saveButton = screen.getByRole("button", { name: "Save" });
    expect(saveButton).not.toBeDisabled();
    fireEvent.click(saveButton);

    expect(onSave).toHaveBeenCalledWith(
      "futureagi-eval",
      expect.objectContaining({
        enabled: true,
        config: expect.objectContaining({ eval_ids: ["76"] }),
      }),
    );
    expect(onClose).toHaveBeenCalled();
  });
});

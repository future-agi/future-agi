import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import PolicyDialog from "./PolicyDialog";
import { MASK_ACTION_WARNING } from "../settings/guardrailChecks";

const { create, update, keys, snackbar } = vi.hoisted(() => ({
  create: vi.fn(),
  update: vi.fn(),
  snackbar: vi.fn(),
  keys: [
    {
      id: "dashboard-one",
      name: "Staging",
      keyPrefix: "sk-test",
      status: "active",
      secret: "DO-NOT-DISPLAY-SECRET",
    },
    {
      id: "dashboard-two",
      name: "Old key",
      keyPrefix: "sk-old",
      status: "revoked",
    },
    {
      // GET /agentcc/api-keys/ returns prefixes that already end in "...".
      id: "dashboard-three",
      name: "Dotted",
      keyPrefix: "sk-agentcc-4...",
      status: "active",
    },
    {
      id: "dashboard-four",
      name: "Expired key",
      keyPrefix: "sk-exp",
      status: "active",
      created_at: "2025-02-14T10:00:00Z",
      expires_at: "2025-03-01T00:00:00Z",
    },
  ],
}));
vi.mock("../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({ data: keys }),
}));
vi.mock("./hooks/useGuardrailPolicies", () => ({
  useCreateGuardrailPolicy: () => ({ mutateAsync: create, isPending: false }),
  useUpdateGuardrailPolicy: () => ({ mutateAsync: update, isPending: false }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: snackbar }));

beforeEach(() => {
  create.mockReset();
  update.mockReset();
  snackbar.mockReset();
});

describe("PolicyDialog", () => {
  it("lists names and prefixes but never secrets, disables revoked keys and saves dashboard IDs", async () => {
    create.mockResolvedValue({ gateway_synced: true });
    render(<PolicyDialog open onClose={vi.fn()} gatewayId="gateway" />);
    await userEvent.type(
      screen.getByRole("textbox", { name: "Name" }),
      "Rollout",
    );
    await userEvent.click(screen.getByRole("combobox", { name: "API keys" }));
    expect(screen.getByText(/Staging \(sk-test…\)/)).toBeInTheDocument();
    expect(
      screen.getByText(/Old key \(sk-old…\)/).closest("li"),
    ).toHaveAttribute("aria-disabled", "true");
    expect(screen.queryByText(/DO-NOT-DISPLAY-SECRET/)).not.toBeInTheDocument();
    expect(
      screen.getByText("Dotted (sk-agentcc-4…) · active"),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByText(/Staging \(sk-test…\)/));
    await userEvent.click(screen.getByRole("button", { name: "Save policy" }));
    await waitFor(() =>
      expect(create).toHaveBeenCalledWith(
        expect.objectContaining({
          scope: "key",
          applied_keys: ["dashboard-one"],
        }),
      ),
    );
  });

  it("saves PII remediation inside check config without a stage field", async () => {
    create.mockResolvedValue({ gateway_synced: true });
    render(<PolicyDialog open onClose={vi.fn()} gatewayId="gateway" />);
    await userEvent.type(
      screen.getByRole("textbox", { name: "Name" }),
      "PII rollout",
    );
    await userEvent.click(screen.getByRole("combobox", { name: "API keys" }));
    await userEvent.click(screen.getByText(/Staging \(sk-test…\)/));
    await userEvent.click(
      screen.getByRole("checkbox", { name: "PII Detection" }),
    );
    await userEvent.click(
      screen.getByRole("combobox", { name: "PII Detection action" }),
    );
    await userEvent.click(screen.getByRole("option", { name: "Log" }));
    await userEvent.click(
      screen.getByRole("combobox", { name: "Remediation" }),
    );
    await userEvent.click(screen.getByRole("option", { name: "Redact" }));
    await userEvent.click(screen.getByRole("button", { name: "Save policy" }));
    await waitFor(() =>
      expect(create).toHaveBeenCalledWith(
        expect.objectContaining({
          checks: [
            expect.objectContaining({
              name: "pii-detection",
              action: "log",
              config: {
                international_formats: true, // as each new PII check
                remediation: "redact",
              },
            }),
          ],
        }),
      ),
    );
    expect(create.mock.calls[0][0].checks[0]).not.toHaveProperty("stage");
  });

  it("offers Redact only on checks that can redact, and saves it", async () => {
    create.mockResolvedValue({ gateway_synced: true });
    render(<PolicyDialog open onClose={vi.fn()} gatewayId="gateway" />);
    await userEvent.type(
      screen.getByRole("textbox", { name: "Name" }),
      "Secret redaction",
    );
    await userEvent.click(screen.getByRole("combobox", { name: "API keys" }));
    await userEvent.click(screen.getByText(/Staging \(sk-test…\)/));
    await userEvent.click(
      screen.getByRole("checkbox", { name: "Prompt Injection" }),
    );
    await userEvent.click(
      screen.getByRole("combobox", { name: "Prompt Injection action" }),
    );
    expect(
      screen.getAllByRole("option").map((option) => option.textContent),
    ).toEqual(["Block", "Warn", "Log"]);
    await userEvent.click(screen.getByRole("option", { name: "Block" }));
    await userEvent.click(
      screen.getByRole("checkbox", { name: "Secret Detection" }),
    );
    await userEvent.click(
      screen.getByRole("combobox", { name: "Secret Detection action" }),
    );
    await userEvent.click(screen.getByRole("option", { name: "Redact" }));
    await userEvent.click(screen.getByRole("button", { name: "Save policy" }));
    await waitFor(() =>
      expect(create).toHaveBeenCalledWith(
        expect.objectContaining({
          checks: expect.arrayContaining([
            expect.objectContaining({
              name: "secret-detection",
              action: "redact",
            }),
          ]),
        }),
      ),
    );
  });

  const monitorNote = "Monitor mode only logs, so content is not redacted.";
  const enforceNote =
    "Pass-through routes such as /v1/responses and /v1/completions get the redaction or are refused.";
  const modeNote = () => screen.getByTestId("pii-remediation-mode-note");

  it("says in an enabled PII Detection row, with its Remediation select, that Monitor mode does not redact", async () => {
    render(<PolicyDialog open onClose={vi.fn()} gatewayId="gateway" />);
    // A new policy starts in Monitor mode; the note shows only once the check
    // is on and its Remediation select is shown.
    expect(
      screen.getByRole("radio", { name: "Monitor (log only)" }),
    ).toBeChecked();
    expect(
      screen.queryByTestId("pii-remediation-mode-note"),
    ).not.toBeInTheDocument();
    await userEvent.click(
      screen.getByRole("checkbox", { name: "PII Detection" }),
    );
    expect(modeNote()).toHaveTextContent(monitorNote);
    expect(modeNote().parentElement).toContainElement(
      screen.getByRole("combobox", { name: "Remediation" }),
    );
  });

  it("replaces the Monitor note with the pass-through note when the mode is switched to Enforce", async () => {
    render(<PolicyDialog open onClose={vi.fn()} gatewayId="gateway" />);
    await userEvent.click(
      screen.getByRole("checkbox", { name: "PII Detection" }),
    );
    expect(modeNote()).toHaveTextContent(monitorNote);
    await userEvent.click(screen.getByRole("radio", { name: "Enforce" }));
    // No transition: the same note re-renders with the Enforce text.
    expect(modeNote()).toHaveTextContent(enforceNote);
    expect(screen.queryByText(monitorNote)).not.toBeInTheDocument();
  });

  it("shows a saved Mask action apart from PII remediation and needs a chosen action before Configure applies", async () => {
    update.mockResolvedValue({ gateway_synced: true });
    const policy = {
      id: "p1",
      name: "Legacy PII",
      scope: "key",
      mode: "enforce",
      applied_keys: ["dashboard-one"],
      is_active: true,
      checks: [
        {
          name: "pii-detection",
          enabled: true,
          action: "mask",
          threshold: 0.4,
          config: { remediation: "mask" },
        },
      ],
    };
    render(
      <PolicyDialog
        open
        onClose={vi.fn()}
        gatewayId="gateway"
        policy={policy}
      />,
    );

    // The action and the remediation are separate settings; the warning
    // speaks only about the action.
    expect(
      screen.getByRole("combobox", { name: "PII Detection action" }),
    ).toHaveTextContent("Mask");
    expect(
      screen.getByRole("combobox", { name: "Remediation" }),
    ).toHaveTextContent("Mask");
    const warning = screen.getByTestId("policy-mask-warning-pii-detection");
    expect(warning).toHaveTextContent(MASK_ACTION_WARNING);
    expect(warning).not.toHaveTextContent(/remediation|nothing is masked/i);

    await userEvent.click(
      screen.getByRole("button", { name: "Configure PII Detection" }),
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Save", exact: true }),
    );
    // Refused: the dialog stays open and the policy keeps Mask.
    expect(screen.getByText("Configure: PII Detection")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("combobox", { name: "Action" }));
    await userEvent.click(screen.getByRole("option", { name: "Block" }));
    await userEvent.click(
      screen.getByRole("button", { name: "Save", exact: true }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Save policy" }));

    await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
    expect(update.mock.calls[0][0].checks).toEqual([
      expect.objectContaining({
        name: "pii-detection",
        action: "block",
        threshold: 0.4,
        config: { remediation: "mask" },
      }),
    ]);
  });

  const maskRefusal =
    "PII Detection: choose Block, Redact, Warn or Log as its action to save this policy.";

  it("refuses Save policy while an untouched check keeps Mask, then saves once a supported action is chosen", async () => {
    update.mockResolvedValue({ gateway_synced: true });
    const onClose = vi.fn();
    const policy = {
      id: "p1",
      name: "Legacy PII",
      scope: "key",
      mode: "enforce",
      applied_keys: ["dashboard-one"],
      is_active: true,
      checks: [
        {
          name: "pii-detection",
          enabled: true,
          action: "mask",
          threshold: 0.4,
        },
        { name: "prompt-injection", enabled: true, action: "block" },
      ],
    };
    render(
      <PolicyDialog
        open
        onClose={onClose}
        gatewayId="gateway"
        policy={policy}
      />,
    );

    // Edits to the name and to another check leave the Mask check as stored.
    await userEvent.type(screen.getByRole("textbox", { name: "Name" }), " v2");
    await userEvent.click(
      screen.getByRole("checkbox", { name: "Prompt Injection" }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Save policy" }));
    expect(screen.getByText(maskRefusal)).toBeInTheDocument();
    expect(update).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();

    await userEvent.click(
      screen.getByRole("combobox", { name: "PII Detection action" }),
    );
    await userEvent.click(screen.getByRole("option", { name: "Log" }));
    await userEvent.click(screen.getByRole("button", { name: "Save policy" }));

    await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
    expect(update.mock.calls[0][0]).toMatchObject({
      name: "Legacy PII v2",
      is_active: true,
    });
    expect(update.mock.calls[0][0].checks).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          name: "pii-detection",
          enabled: true,
          action: "log",
          threshold: 0.4,
        }),
        expect.objectContaining({
          name: "prompt-injection",
          enabled: false,
          action: "block",
        }),
      ]),
    );
  });

  it("shows a turned-off check's Mask action, refuses Save active or not, and deactivates once Log is chosen", async () => {
    update.mockResolvedValue({ gateway_synced: true });
    const policy = {
      id: "p2",
      name: "Legacy off",
      scope: "key",
      mode: "enforce",
      applied_keys: ["dashboard-one"],
      is_active: true,
      checks: [
        {
          name: "pii-detection",
          enabled: false,
          action: "mask",
          threshold: 0.4,
        },
      ],
    };
    render(
      <PolicyDialog
        open
        onClose={vi.fn()}
        gatewayId="gateway"
        policy={policy}
      />,
    );

    expect(
      screen.getByRole("checkbox", { name: "PII Detection" }),
    ).not.toBeChecked();
    expect(
      screen.getByRole("combobox", { name: "PII Detection action" }),
    ).toHaveTextContent("Mask");
    expect(
      screen.getByTestId("policy-mask-warning-pii-detection"),
    ).toHaveTextContent(MASK_ACTION_WARNING);
    // Only the action is shown for a check turned off.
    expect(
      screen.queryByRole("button", { name: "Configure PII Detection" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("combobox", { name: "Remediation" }),
    ).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Save policy" }));
    expect(screen.getByText(maskRefusal)).toBeInTheDocument();
    expect(update).not.toHaveBeenCalled();

    // Deactivating alone does not save a Mask action either.
    await userEvent.click(screen.getByRole("checkbox", { name: "Active" }));
    await userEvent.click(screen.getByRole("button", { name: "Save policy" }));
    expect(update).not.toHaveBeenCalled();

    await userEvent.click(
      screen.getByRole("combobox", { name: "PII Detection action" }),
    );
    await userEvent.click(screen.getByRole("option", { name: "Log" }));
    await userEvent.click(screen.getByRole("button", { name: "Save policy" }));

    await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
    expect(update.mock.calls[0][0]).toMatchObject({ is_active: false });
    expect(update.mock.calls[0][0].checks).toEqual([
      expect.objectContaining({
        name: "pii-detection",
        enabled: false,
        action: "log",
        threshold: 0.4,
      }),
    ]);
  });

  it("points a Mask action this dialog does not list to the policy API", async () => {
    const policy = {
      id: "p3",
      name: "Legacy custom",
      scope: "key",
      mode: "monitor",
      applied_keys: ["dashboard-one"],
      is_active: false,
      checks: [{ name: "deployed-custom", enabled: false, action: "mask" }],
    };
    render(
      <PolicyDialog
        open
        onClose={vi.fn()}
        gatewayId="gateway"
        policy={policy}
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: "Save policy" }));
    expect(
      screen.getByText(
        "deployed-custom: set its action to Block, Warn or Log using the policy API to save this policy.",
      ),
    ).toBeInTheDocument();
    expect(update).not.toHaveBeenCalled();
  });

  it("shows field errors returned by the API and surfaces gateway warnings", async () => {
    // The shape src/utils/axios.js rejects with: the 400 body spread flat,
    // field errors under `details`, `result` a one-line string.
    create.mockRejectedValueOnce({
      status: false,
      type: "validation_error",
      code: "invalid",
      result: "applied_keys: Unknown or unauthorized key IDs",
      attr: "applied_keys",
      details: { applied_keys: ["Unknown or unauthorized key IDs"] },
      statusCode: 400,
    });
    create.mockResolvedValueOnce({
      gateway_synced: false,
      gateway_warning: "Sync pending",
    });
    render(<PolicyDialog open onClose={vi.fn()} gatewayId="gateway" />);
    await userEvent.type(
      screen.getByRole("textbox", { name: "Name" }),
      "Rollout",
    );
    await userEvent.click(screen.getByRole("button", { name: "Save policy" }));
    expect(
      screen.getByText("Select at least one active key."),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("combobox", { name: "API keys" }));
    await userEvent.click(screen.getByText(/Staging \(sk-test…\)/));
    await userEvent.click(screen.getByRole("button", { name: "Save policy" }));
    // Inline under the key picker, not as a form-level message.
    expect(
      await screen.findByText("Unknown or unauthorized key IDs"),
    ).toHaveClass("MuiFormHelperText-root");
    await userEvent.click(screen.getByRole("button", { name: "Save policy" }));
    await waitFor(() =>
      expect(snackbar).toHaveBeenCalledWith("Sync pending", {
        variant: "warning",
      }),
    );
  });

  it("treats past-expiry keys as expired with their creation timestamp and disables selecting them", async () => {
    render(<PolicyDialog open onClose={vi.fn()} gatewayId="gateway" />);
    await userEvent.click(screen.getByRole("combobox", { name: "API keys" }));
    const expiredOption = screen
      .getByText(/Expired key \(sk-exp…\) · expired · created 2025-02-14/)
      .closest("li");
    expect(expiredOption).toHaveAttribute("aria-disabled", "true");
    // Route enforceability disclosure is visible in the dialog
    expect(
      screen.getByTestId("policy-route-enforceability-note"),
    ).toHaveTextContent(
      "On the routes for images, rerank, transcription, translation, files and batches, a check set to Block in an Enforce policy refuses every request, even one without a match.",
    );
  });
});

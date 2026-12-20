import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";

import axios from "src/utils/axios";
import { catalogEntry } from "../catalog";
import { normalizeGuardrails, ruleRows } from "../catalog/rule-model";
import { useRuleActions } from "../hooks/useRuleActions";
import RuleDrawer from "../rules/RuleDrawer";
import PolicyDialog from "../PolicyDialog";
import { renderPage } from "./helpers";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({
    data: [
      {
        id: "key-uuid-1",
        name: "key-alpha",
        keyPrefix: "sk-agentcc-aa",
        status: "active",
      },
    ],
  }),
}));

function RemoveRuleHarness({ initialGuardrails }) {
  const [guardrails, setGuardrails] = React.useState(initialGuardrails);
  const rows = ruleRows(normalizeGuardrails(guardrails));
  const [activeId, setActiveId] = React.useState(rows[0]?.id ?? null);
  const { removeRule, canRemoveRule } = useRuleActions({
    gatewayId: "gw-1",
    saved: guardrails,
  });
  const activeRow = rows.find((r) => r.id === activeId) || null;

  return (
    <div>
      <ul data-testid="rule-list">
        {rows.map((r) => (
          <li key={r.id}>{r.label}</li>
        ))}
      </ul>
      <RuleDrawer
        open={Boolean(activeRow)}
        meta={activeRow ? catalogEntry(activeRow.id) : null}
        row={activeRow}
        canRemove={canRemoveRule}
        onClose={() => setActiveId(null)}
        onSave={vi.fn()}
        onRemove={async () => {
          const res = await removeRule(activeRow);
          setGuardrails((prev) => ({
            ...prev,
            rules: (prev.rules || []).filter((r) => r.name !== activeRow.ruleName),
          }));
          return res;
        }}
      />
    </div>
  );
}

RemoveRuleHarness.propTypes = {
  initialGuardrails: PropTypes.object,
};

describe("Round-3 Guardrails UI: Remove rule & key-scoped policy isolation", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("removes a rule from DOM and persists via update-config even when checks: [] sits alongside rules[]", async () => {
    const postSpy = vi.spyOn(axios, "post").mockResolvedValue({
      data: { result: { version: 4, gateway_synced: true } },
    });

    const initialGuardrails = {
      checks: [],
      rules: [
        {
          name: "input-validation",
          enabled: true,
          action: "block",
          config: { deny_patterns: ["forbidden-[0-9]+"] },
        },
        {
          name: "pii-detector",
          enabled: true,
          action: "block",
          config: {},
        },
      ],
    };

    renderPage(<RemoveRuleHarness initialGuardrails={initialGuardrails} />);

    expect(
      within(screen.getByTestId("rule-list")).getByText("Input validation"),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("rule-list")).getByText("PII detection"),
    ).toBeInTheDocument();

    // Open confirm dialog via Remove button in RuleDrawer
    fireEvent.click(screen.getByRole("button", { name: "Remove" }));
    const confirmDialog = await screen.findByRole("dialog", {
      name: "Remove rule?",
    });
    fireEvent.click(
      within(confirmDialog).getByRole("button", { name: "Remove rule" }),
    );

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledTimes(1);
    });
    const [url, body] = postSpy.mock.calls[0];
    expect(url).toBe("/agentcc/gateways/gw-1/update-config/");
    expect(body.guardrails.rules.map((r) => r.name)).toEqual(["pii-detector"]);

    await waitFor(() => {
      expect(
        within(screen.getByTestId("rule-list")).queryByText("Input validation"),
      ).not.toBeInTheDocument();
    });
    expect(
      within(screen.getByTestId("rule-list")).getByText("PII detection"),
    ).toBeInTheDocument();
  });

  it("saving a key-scoped policy patches scope=key on guardrail-policies and never touches org-wide rules", async () => {
    const patchSpy = vi.spyOn(axios, "patch").mockResolvedValue({
      data: { result: { id: "pol-key-1", scope: "key", gateway_synced: true } },
    });
    const postSpy = vi.spyOn(axios, "post").mockResolvedValue({
      data: { result: { id: "pol-key-1", scope: "key", gateway_synced: true } },
    });
    const onClose = vi.fn();

    renderPage(
      <PolicyDialog
        open
        gatewayId="gw-1"
        onClose={onClose}
        policy={{
          id: "pol-key-1",
          name: "Key PII Policy",
          description: "Enforce PII for key-alpha only",
          scope: "key",
          mode: "enforce",
          is_active: true,
          applied_keys: ["key-uuid-1"],
          checks: [
            {
              name: "pii-detection",
              enabled: true,
              action: "block",
              threshold: 0.8,
              config: {},
            },
          ],
        }}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Save policy" }));

    await waitFor(() => {
      expect(patchSpy).toHaveBeenCalledTimes(1);
    });
    const [url, payload] = patchSpy.mock.calls[0];
    expect(url).toBe("/agentcc/guardrail-policies/pol-key-1/");
    expect(payload.scope).toBe("key");
    expect(payload.applied_keys).toEqual(["key-uuid-1"]);
    // Must never send an org-config or update-config mutation
    expect(postSpy).not.toHaveBeenCalled();
  });
});

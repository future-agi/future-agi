import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";

import axios from "src/utils/axios";
import {
  UNPRICED_COST_SOURCE,
  UNPRICED_LABEL,
  UNPRICED_TOOLTIP,
  formatDateTime,
} from "../../utils/formatters";
import {
  GUARDRAIL_SECRET_KEYS,
  guardrailsWithPlaintextSecrets,
  maskSensitiveConfig,
} from "../../hooks/useConfigPatch";
import { GatewayProvider } from "../../context/GatewayContext";
import GatewayGuard from "../../components/GatewayGuard";
import { orgModelPageId, orgServedRoutes } from "../../models/orgServed";
import {
  guardrailTotalItems,
  guardrailTotals,
} from "../hooks/useGuardrailKpis";
import { catalogEntry } from "../catalog";
import { formIsComplete, incompleteReason } from "../catalog/form-model";
import { ruleRows } from "../catalog/rule-model";
import CheckForm from "../rules/CheckForm";
import RuleDrawer from "../rules/RuleDrawer";
import AddCheckDialog from "../rules/AddCheckDialog";
import { renderPage } from "./helpers";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

describe("OME-1848: gateway formatter exports preserved for dev consumers", () => {
  it("exports UNPRICED constants and formatDateTime with hour and minute", () => {
    expect(UNPRICED_COST_SOURCE).toBe("unpriced");
    expect(UNPRICED_LABEL).toBe("Unpriced");
    expect(UNPRICED_TOOLTIP).toContain("No price is set for this model");
    const formatted = formatDateTime("2026-10-19T14:35:00Z");
    expect(formatted).toMatch(/2026/);
    expect(formatted).toMatch(/\d{1,2}:\d{2}/);
  });
});

describe("OME-1853: native jsdom Web Storage supports Storage.prototype spies and Object.keys", () => {
  it("records writes via Storage.prototype spy and enumerates keys via Object.keys", () => {
    sessionStorage.clear();
    const spy = vi.spyOn(Storage.prototype, "setItem");
    sessionStorage.setItem("handoff_key", "payload");
    expect(spy).toHaveBeenCalledWith("handoff_key", "payload");
    expect(Object.keys(sessionStorage)).toContain("handoff_key");
    expect(Object.keys(sessionStorage)).not.toContain("map");
    spy.mockRestore();
    sessionStorage.clear();
  });
});

describe("OME-1850: Full Config masks partner guardrail secrets", () => {
  it("recursively replaces plaintext partner guardrail credentials with __encrypted__", () => {
    const config = {
      guardrails: {
        rules: [
          {
            name: "lakera-guard",
            config: {
              provider: "lakera",
              api_key: "synthetic-partner-credential-value",
            },
          },
        ],
        checks: {
          "aws-bedrock": {
            config: {
              access_key: "synthetic-access-value",
              secret_key: "synthetic-secret-value",
              region: "us-east-1",
            },
          },
        },
      },
    };
    const masked = maskSensitiveConfig(config);
    expect(masked.guardrails.rules[0].config.api_key).toBe("__encrypted__");
    expect(masked.guardrails.checks["aws-bedrock"].config.access_key).toBe(
      "__encrypted__",
    );
    expect(masked.guardrails.checks["aws-bedrock"].config.secret_key).toBe(
      "__encrypted__",
    );
    expect(masked.guardrails.checks["aws-bedrock"].config.region).toBe(
      "us-east-1",
    );
  });

  it("treats client_id as a guardrail secret for masking and encrypted org-config routing", () => {
    expect(GUARDRAIL_SECRET_KEYS).toContain("client_id");

    const crowdstrikePatch = {
      rules: [
        {
          name: "crowdstrike-aidr",
          config: {
            client_id: "synthetic-crowdstrike-client-id",
            client_secret: "synthetic-crowdstrike-client-secret",
          },
        },
      ],
    };

    expect(guardrailsWithPlaintextSecrets(crowdstrikePatch, {})).toEqual([
      "crowdstrike-aidr",
    ]);

    const masked = maskSensitiveConfig({ guardrails: crowdstrikePatch });
    expect(masked.guardrails.rules[0].config.client_id).toBe("__encrypted__");
    expect(masked.guardrails.rules[0].config.client_secret).toBe(
      "__encrypted__",
    );
  });
});

describe("OME-1857: P2 gateway UI fixes", () => {
  it("Item 4: orgServed normalizes object-shaped provider models", () => {
    const providers = [
      {
        id: "openai",
        models: [{ id: "gpt-4o-mini" }, { name: "gpt-4o" }],
        pushed: true,
      },
    ];
    expect(orgModelPageId(providers, "openai", { id: "gpt-4o-mini" })).toBe(
      "openai/gpt-4o-mini",
    );
    expect(orgServedRoutes(providers, "openai/gpt-4o")).toHaveLength(1);
  });

  it("Item 5: guardrail KPIs restore Avg latency when samples exist and distinguish missing samples from 0ms", () => {
    const withLatency = guardrailTotalItems(
      guardrailTotals({
        overview: {
          data: { total_requests: 10, avg_guardrail_latency_ms: 14.4 },
        },
        rules: { isLoading: true },
        trends: { isLoading: true },
      }),
    );
    expect(withLatency.find((i) => i.label === "Avg latency")?.value).toBe(
      "14ms",
    );

    const withZero = guardrailTotalItems(
      guardrailTotals({
        overview: { data: { total_requests: 10, avg_guardrail_latency_ms: 0 } },
        rules: { isLoading: true },
        trends: { isLoading: true },
      }),
    );
    expect(withZero.find((i) => i.label === "Avg latency")?.value).toBe("0ms");

    const withoutSamples = guardrailTotalItems(
      guardrailTotals({
        overview: { data: { total_requests: 10 } },
        rules: { isLoading: true },
        trends: { isLoading: true },
      }),
    );
    expect(
      withoutSamples.find((i) => i.label === "Avg latency"),
    ).toBeUndefined();
  });

  it("Item 6: input-validation labels lengths in bytes and refuses min > max", () => {
    const meta = catalogEntry("input-validation");
    const minField = meta.fields.find((f) => f.key === "min_message_length");
    const maxField = meta.fields.find((f) => f.key === "max_message_length");
    const totalField = meta.fields.find((f) => f.key === "max_total_length");
    expect(minField.label).toContain("(bytes)");
    expect(maxField.label).toContain("(bytes)");
    expect(totalField.label).toContain("(bytes)");

    const badValues = {
      fields: { min_message_length: "500", max_message_length: "100" },
    };
    expect(formIsComplete(meta, badValues)).toBe(false);
    expect(incompleteReason(meta, badValues)).toMatch(
      /cannot exceed max message length/i,
    );

    const goodValues = {
      fields: { min_message_length: "10", max_message_length: "100" },
    };
    expect(formIsComplete(meta, goodValues)).toBe(true);
  });

  it("Item 7: custom webhook/expression checks render read-only externally managed config with masked secrets", () => {
    renderPage(
      <CheckForm
        meta={null}
        checkName="custom-webhook"
        values={{ enabled: true, action: "block", threshold: 0.8, fields: {} }}
        onChange={vi.fn()}
        check={{
          name: "custom-webhook",
          config: {
            url: "https://hooks.acme.test/check",
            api_key: "secret-val",
          },
        }}
      />,
    );
    const box = screen.getByTestId("externally-managed-check-config");
    expect(box).toHaveTextContent(/Externally managed configuration/i);
    expect(box).toHaveTextContent("https://hooks.acme.test/check");
    expect(box).not.toHaveTextContent("secret-val");
    expect(box).toHaveTextContent("__encrypted__");
  });

  it("Item 9: GatewayGuard retry button stays disabled until real GatewayProvider refetch settles", async () => {
    let resolveSecond;
    let gatewayListCalls = 0;
    const getSpy = vi.spyOn(axios, "get").mockImplementation((url) => {
      if (url === "/agentcc/gateways/") {
        gatewayListCalls += 1;
        if (gatewayListCalls === 1) {
          return Promise.resolve({ data: { result: [] } });
        }
        return new Promise((resolve) => {
          resolveSecond = resolve;
        });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    renderPage(
      <GatewayProvider>
        <GatewayGuard>
          <div>Gateway content</div>
        </GatewayGuard>
      </GatewayProvider>,
    );

    const retryBtn = await screen.findByRole("button", { name: "Try again" });
    fireEvent.click(retryBtn);

    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Trying again..." }),
      ).toBeDisabled(),
    );

    resolveSecond({ data: { result: [{ id: "gw-1", name: "Primary" }] } });
    expect(await screen.findByText("Gateway content")).toBeInTheDocument();
    getSpy.mockRestore();
  });

  it("Item 10: AddCheckDialog action radios support ArrowRight keyboard navigation", async () => {
    const user = userEvent.setup();
    renderPage(
      <AddCheckDialog
        open
        configured={new Set()}
        onClose={vi.fn()}
        onPick={vi.fn()}
        onSave={vi.fn()}
      />,
    );
    // Pick a builtin check to reach step 2 (action radios)
    await user.click(await screen.findByText("PII detection"));
    const blockRadio = await screen.findByRole("radio", { name: "Block" });
    expect(blockRadio).toHaveAttribute("aria-checked", "true");
    blockRadio.focus();
    fireEvent.keyDown(blockRadio, { key: "ArrowRight" });
    const warnRadio = screen.getByRole("radio", { name: "Warn" });
    expect(warnRadio).toHaveAttribute("aria-checked", "true");
  });

  it("Item 12: failed stats read marks rule activity with a dash instead of zeros", () => {
    const rows = ruleRows(
      { checks: { "pii-detection": { enabled: true, action: "block" } } },
      { ruleStatsState: "error", feedbackState: "error" },
    );
    expect(rows[0].triggers).toBeNull();
    expect(rows[0].blocked).toBeNull();
    expect(rows[0].statsState).toBe("error");
    expect(rows[0].feedbackState).toBe("error");

    renderPage(
      <RuleDrawer
        open
        meta={catalogEntry("pii-detection")}
        row={rows[0]}
        onClose={vi.fn()}
        onSave={vi.fn()}
        onRetryStats={vi.fn()}
      />,
    );
    const group = screen.getByRole("group", {
      name: "Rule activity, last 7 days",
    });
    expect(within(group).getAllByText("\u2014")).toHaveLength(3);
  });

  it("Item 13: a slow save from rule A never closes rule B when the drawer switches", async () => {
    let resolveSaveA;
    const onSave = vi.fn(
      () =>
        new Promise((resolve) => {
          resolveSaveA = resolve;
        }),
    );
    const onClose = vi.fn();
    const rowA = ruleRows({
      checks: { "pii-detection": { enabled: true, action: "block" } },
    })[0];
    const rowB = ruleRows({
      checks: { "prompt-injection": { enabled: true, action: "warn" } },
    })[0];

    const view = renderPage(
      <RuleDrawer
        open
        meta={catalogEntry("pii-detection")}
        row={rowA}
        onClose={onClose}
        onSave={onSave}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));

    // Switch drawer to rule B before rule A's save resolves
    view.rerender(
      <RuleDrawer
        open
        meta={catalogEntry("prompt-injection")}
        row={rowB}
        onClose={onClose}
        onSave={onSave}
      />,
    );
    resolveSaveA({ gateway_synced: true });
    await new Promise((r) => setTimeout(r, 20));
    expect(onClose).not.toHaveBeenCalled();
  });
});

import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";

import { catalogEntry } from "../../catalog";
import { normalizeGuardrails } from "../../catalog/rule-model";
import { useRuleActions } from "../useRuleActions";

const { get, post, remove, snack } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  remove: vi.fn(),
  snack: vi.fn(),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get, post, delete: remove },
  };
});
vi.mock("notistack", () => ({ enqueueSnackbar: snack }));

const RULES = {
  rules: [
    {
      name: "pii-detection",
      stage: "pre",
      mode: "sync",
      action: "block",
      threshold: 0.5,
      enabled: true,
      config: { entities: ["email"] },
    },
    {
      name: "lakera-guard",
      action: "warn",
      threshold: 0.7,
      enabled: true,
      config: { provider: "lakera", api_key: "__encrypted__" },
      _policy: "policy-1",
    },
  ],
};

function wrapper({ children }) {
  const client = new QueryClient({
    mutationCache: new MutationCache({ onError: () => {} }),
    defaultOptions: { mutations: { retry: false }, queries: { retry: false } },
  });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}
wrapper.propTypes = { children: PropTypes.node };

const setup = (saved, orgConfig = null) =>
  renderHook(() => useRuleActions({ gatewayId: "gw-1", saved, orgConfig }), {
    wrapper,
  }).result;

const lastToast = () => snack.mock.calls.at(-1);

describe("useRuleActions", () => {
  beforeEach(() => {
    get.mockReset();
    post.mockReset();
    remove.mockReset();
    remove.mockResolvedValue({
      data: { result: { version: 9, gateway_synced: true } },
    });
    snack.mockReset();
    post.mockResolvedValue({
      data: { result: { version: 9, gateway_synced: true } },
    });
  });

  it("saves one rule through update-guardrail, keeping its credential policy", async () => {
    const actions = setup(RULES);
    const checks = normalizeGuardrails(RULES).checks;
    await act(() =>
      actions.current.saveRule({
        catalogName: "lakera-guard",
        meta: catalogEntry("lakera-guard"),
        check: checks["lakera-guard"],
        form: {
          enabled: true,
          action: "block",
          threshold: 0.9,
          fields: { api_key: "", endpoint: "", categories: [] },
        },
      }),
    );
    expect(post).toHaveBeenCalledTimes(1);
    const [url, body] = post.mock.calls[0];
    expect(url).toBe("/agentcc/gateways/gw-1/update-guardrail/");
    expect(body).toEqual({
      name: "lakera-guard",
      config: expect.objectContaining({
        action: "block",
        threshold: 0.9,
        _policy: "policy-1",
        config: { provider: "lakera", api_key: "__encrypted__" },
      }),
    });
    expect(lastToast()).toEqual(["Lakera Guard saved", { variant: "success" }]);
  });

  it("says so when the gateway has not picked the change up", async () => {
    post.mockResolvedValue({
      data: {
        result: {
          gateway_synced: false,
          gateway_warning: "Config saved but gateway sync failed.",
        },
      },
    });
    const actions = setup(RULES);
    await act(() =>
      actions.current.toggleRule(
        {
          id: "pii-detection",
          ruleName: "pii-detection",
          label: "PII detection",
        },
        false,
      ),
    );
    expect(post.mock.calls[0]).toEqual([
      "/agentcc/gateways/gw-1/toggle-guardrail/",
      { name: "pii-detection", enabled: false },
      expect.any(Object),
    ]);
    expect(lastToast()).toEqual([
      "Saved, but the gateway did not apply it: Config saved but gateway sync failed.",
      { variant: "warning" },
    ]);
  });

  // An edit Django stored but the gateway did not apply: one toast, the
  // warning; never "saved", never "Could not save".
  it("says so when the gateway has not applied an edited rule, and never that it was saved", async () => {
    post.mockResolvedValue({
      data: {
        result: {
          gateway_synced: false,
          gateway_warning: "Config saved but gateway sync failed.",
        },
      },
    });
    const actions = setup(RULES);
    const checks = normalizeGuardrails(RULES).checks;
    // It rejects (the drawer stays open and shows why) after its one warning.
    await act(() =>
      expect(
        actions.current.saveRule({
          catalogName: "pii-detection",
          meta: catalogEntry("pii-detection"),
          check: checks["pii-detection"],
          form: { enabled: true, action: "warn", threshold: 0.5, fields: {} },
        }),
      ).rejects.toThrow(
        "Saved, but the gateway did not apply it: Config saved but gateway sync failed.",
      ),
    );
    expect(post.mock.calls[0][0]).toBe(
      "/agentcc/gateways/gw-1/update-guardrail/",
    );
    expect(snack.mock.calls).toEqual([
      [
        "Saved, but the gateway did not apply it: Config saved but gateway sync failed.",
        { variant: "warning" },
      ],
    ]);
  });

  // toggle-guardrail switches a check where the section stores it: a
  // checks list in the policy that wrote it, a checks map in the map.
  it("switches a check of a section stored as a checks list by its stored name", async () => {
    const saved = {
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
    };
    const actions = setup(saved);
    await act(() =>
      actions.current.toggleRule(
        {
          id: "pii-detection",
          ruleName: "pii-detector",
          label: "PII detection",
        },
        false,
      ),
    );
    expect(post.mock.calls[0]).toEqual([
      "/agentcc/gateways/gw-1/toggle-guardrail/",
      { name: "pii-detector", enabled: false },
      expect.any(Object),
    ]);
  });

  it("edits a check of a checks map in the map: only the keys the form changed", async () => {
    const saved = {
      checks: {
        "pii-detection": {
          enabled: true,
          action: "mask",
          confidence_threshold: 0.6,
        },
      },
    };
    const actions = setup(saved);
    await act(() =>
      actions.current.saveRule({
        catalogName: "pii-detection",
        meta: catalogEntry("pii-detection"),
        check: saved.checks["pii-detection"],
        form: { enabled: true, action: "mask", threshold: 0.4, fields: {} },
      }),
    );
    expect(post.mock.calls[0]).toEqual([
      "/agentcc/gateways/gw-1/update-guardrail/",
      { name: "pii-detection", config: { confidence_threshold: 0.4 } },
      expect.any(Object),
    ]);
  });

  it("sends nothing for a checks-map edit that changes nothing, and says so", async () => {
    const saved = {
      checks: { "pii-detection": { enabled: true, action: "mask" } },
    };
    const actions = setup(saved);
    await act(() =>
      actions.current.saveRule({
        catalogName: "pii-detection",
        meta: catalogEntry("pii-detection"),
        check: saved.checks["pii-detection"],
        form: { enabled: true, action: "mask", threshold: 0, fields: {} },
      }),
    );
    expect(post).not.toHaveBeenCalled();
    expect(lastToast()).toEqual(["No changes to save", { variant: "info" }]);
  });

  it("reports each warning a write comes back with", async () => {
    post.mockResolvedValue({
      data: {
        result: {
          gateway_synced: true,
          warnings: [{ message: "Check timeout capped at 30000 ms." }],
        },
      },
    });
    const actions = setup(RULES);
    await act(() => actions.current.saveTimeout(90000));
    expect(lastToast()).toEqual([
      "Check timeout capped at 30000 ms.",
      { variant: "warning" },
    ]);
  });

  it("removes a rule by saving the section without it", async () => {
    const actions = setup(RULES);
    await act(() =>
      actions.current.removeRule({
        id: "pii-detection",
        ruleName: "pii-detection",
        label: "PII detection",
      }),
    );
    const [url, body] = post.mock.calls[0];
    expect(url).toBe("/agentcc/gateways/gw-1/update-config/");
    // A guardrails-only patch: nothing else in the org config is sent.
    expect(Object.keys(body)).toEqual(["guardrails"]);
    expect(body.guardrails.rules.map((rule) => rule.name)).toEqual([
      "lakera-guard",
    ]);
    expect(body.guardrails.rules[0]._policy).toBe("policy-1");
    expect(lastToast()).toEqual([
      "PII detection removed",
      { variant: "success" },
    ]);
  });

  // A row's switch (toggle-guardrail) stores an empty `checks` map beside the
  // rules; a section never switched has none, or an empty list.
  it.each([
    ["the empty map a switch leaves", { checks: {} }],
    ["an empty list", { checks: [] }],
    ["none", {}],
  ])("removes the last rule beside %s in checks", async (_state, carrier) => {
    const actions = setup({
      ...carrier,
      rules: [RULES.rules[0]],
      fail_open: false,
    });
    await act(() =>
      actions.current.removeRule({
        id: "pii-detection",
        ruleName: "pii-detection",
        label: "PII detection",
      }),
    );
    expect(post.mock.calls[0][0]).toBe(
      "/agentcc/gateways/gw-1/update-config/",
    );
    expect(post.mock.calls[0][1]).toEqual({ guardrails: { rules: [] } });
    expect(lastToast()).toEqual([
      "PII detection removed",
      { variant: "success" },
    ]);
  });

  it("removes one of two rules beside the empty map a switch leaves", async () => {
    const actions = setup({ ...RULES, checks: {} });
    await act(() =>
      actions.current.removeRule({
        id: "pii-detection",
        ruleName: "pii-detection",
        label: "PII detection",
      }),
    );
    expect(post.mock.calls[0][1]).toEqual({
      guardrails: { rules: [RULES.rules[1]] },
    });
  });

  // Array-shaped policy-synced checks cannot be removed via DELETE update-guardrail
  // (dev only accepts POST on update-guardrail); removal must happen on Policies.
  it("refuses DELETE update-guardrail for array-shaped policy checks and exposes canRemoveRule=false", async () => {
    const saved = {
      enabled: true,
      checks: [
        {
          name: "pii-detector",
          enabled: true,
          action: "block",
          threshold: 0.6,
          config: { entities: ["EMAIL_ADDRESS"] },
          _policy: "policy-pii",
        },
        {
          name: "openai-moderation",
          enabled: true,
          action: "warn",
          threshold: 0.9,
          config: { api_key: "__encrypted__" },
          _policy: "policy-mod",
        },
      ],
    };
    const actions = setup(saved);
    expect(actions.current.canRemoveRule).toBe(false);
    await act(() =>
      expect(
        actions.current.removeRule({
          id: "pii-detection",
          ruleName: "pii-detector",
          label: "PII detection",
        }),
      ).rejects.toThrow("Policies tab"),
    );
    expect(remove).not.toHaveBeenCalled();
    expect(post).not.toHaveBeenCalled();
  });

  it("never sends a new partner API key in plaintext to update-guardrail (routes via org-configs when available)", async () => {
    const orgConfig = {
      guardrails: RULES,
      routing: { strategy: "default" },
      privacy: { retention: { request_log_days: 30 } },
    };
    // Somebody cleared the days since the page was read.
    get.mockResolvedValue({ data: { result: { ...orgConfig, privacy: {} } } });
    const actions = setup(RULES, orgConfig);
    await act(() =>
      actions.current.saveRule({
        catalogName: "lakera-guard",
        meta: catalogEntry("lakera-guard"),
        check: null,
        form: {
          enabled: true,
          action: "block",
          threshold: 0.8,
          fields: {
            api_key: "dummy-partner-credential-for-test",
            endpoint: "",
            categories: [],
          },
        },
      }),
    );
    expect(post).toHaveBeenCalledTimes(1);
    const [url, body] = post.mock.calls[0];
    expect(url).toBe("/agentcc/org-configs/");
    expect(url).not.toContain("update-guardrail");
    expect(body.routing).toEqual({ strategy: "default" });
    expect(body.privacy).toEqual({});
    expect(body.guardrails).toBeDefined();
  });

  it("rejects saving a new partner API key via update-guardrail when orgConfig is unavailable", async () => {
    const actions = setup(RULES);
    await act(() =>
      expect(
        actions.current.saveRule({
          catalogName: "lakera-guard",
          meta: catalogEntry("lakera-guard"),
          check: null,
          form: {
            enabled: true,
            action: "block",
            threshold: 0.8,
            fields: {
              api_key: "dummy-partner-credential-for-test",
              endpoint: "",
              categories: [],
            },
          },
        }),
      ).rejects.toThrow(/unencrypted/i),
    );
    expect(post).not.toHaveBeenCalled();
  });

  it("saves the check timeout on its own", async () => {
    const actions = setup(RULES);
    await act(() => actions.current.saveTimeout(3000));
    expect(post.mock.calls[0][0]).toBe("/agentcc/gateways/gw-1/update-config/");
    expect(post.mock.calls[0][1]).toEqual({ guardrails: { timeout_ms: 3000 } });
  });

  it("shows the server's reason when a save is refused", async () => {
    post.mockRejectedValue({
      message: "guardrail_policy_not_in_org",
      statusCode: 400,
    });
    const actions = setup(RULES);
    await act(async () => {
      await expect(
        actions.current.toggleRule(
          {
            id: "pii-detection",
            ruleName: "pii-detection",
            label: "PII detection",
          },
          true,
        ),
      ).rejects.toBeTruthy();
    });
    expect(lastToast()[1]).toEqual({ variant: "error" });
    expect(snack.mock.calls.some(([, o]) => o.variant === "success")).toBe(
      false,
    );
  });

  // A section with the policy sync's checks list and a rule beside it: the
  // rule's row is edited as the rule it is stored as.
  const MIXED = {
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
    ],
  };

  it("edits a rule beside a checks list as the stored rule, keeping its policy and stage", async () => {
    const actions = setup(MIXED);
    const checks = normalizeGuardrails(MIXED).checks;
    await act(() =>
      actions.current.saveRule({
        catalogName: "lakera-guard",
        meta: catalogEntry("lakera-guard"),
        check: checks["lakera-guard"],
        form: {
          enabled: true,
          action: "warn",
          threshold: 0.9,
          fields: { api_key: "", endpoint: "", categories: [] },
        },
      }),
    );
    expect(post).toHaveBeenCalledTimes(1);
    const [url, body] = post.mock.calls[0];
    expect(url).toBe("/agentcc/gateways/gw-1/update-guardrail/");
    expect(body).toEqual({
      name: "lakera-guard",
      config: {
        ...MIXED.rules[0],
        threshold: 0.9,
      },
    });
  });

  it("saves a new credential for a rule beside a checks list into that rule, leaving the checks list as stored", async () => {
    const orgConfig = { guardrails: MIXED, routing: { strategy: "default" } };
    get.mockResolvedValue({ data: { result: orgConfig } });
    const actions = setup(MIXED, orgConfig);
    const checks = normalizeGuardrails(MIXED).checks;
    await act(() =>
      actions.current.saveRule({
        catalogName: "lakera-guard",
        meta: catalogEntry("lakera-guard"),
        check: checks["lakera-guard"],
        form: {
          enabled: true,
          action: "warn",
          threshold: 0.7,
          fields: {
            api_key: "dummy-partner-credential-for-test",
            endpoint: "",
            categories: [],
          },
        },
      }),
    );
    expect(post).toHaveBeenCalledTimes(1);
    const [url, body] = post.mock.calls[0];
    expect(url).toBe("/agentcc/org-configs/");
    expect(body.guardrails.checks).toEqual(MIXED.checks);
    expect(body.guardrails.rules).toHaveLength(1);
    expect(body.guardrails.rules[0]).toEqual(
      expect.objectContaining({
        name: "lakera-guard",
        stage: "pre",
        mode: "sync",
        _policy: "policy-1",
      }),
    );
    expect(body.guardrails.rules[0].config).toEqual(
      expect.objectContaining({
        provider: "lakera",
        api_key: "dummy-partner-credential-for-test",
      }),
    );
  });

  it("allows removing a rules[] entry even when a global policy checks[] list is present", async () => {
    const { normalizeGuardrails } = await import("../../catalog/rule-model");
    const saved = {
      checks: [
        { name: "pii", enabled: true, action: "block", _policy: "pol-1" },
      ],
      rules: [
        {
          name: "input-validation",
          enabled: true,
          action: "block",
          config: { deny_regex: ["bad"] },
        },
      ],
    };
    const normalized = normalizeGuardrails(saved);
    expect(normalized.checks.pii).toBeDefined();
    expect(normalized.checks["input-validation"]).toBeDefined();

    remove.mockResolvedValueOnce({
      data: { result: { action: "removed", version: 7, gateway_synced: true } },
    });

    const actions = setup(saved);

    expect(actions.current.canRemoveRow({ id: "pii", ruleName: "pii" })).toBe(
      false,
    );
    expect(
      actions.current.canRemoveRow({
        id: "input_validation",
        ruleName: "input-validation",
      }),
    ).toBe(true);

    await act(async () => {
      await actions.current.removeRule({
        id: "input_validation",
        ruleName: "input-validation",
        label: "Input validation",
      });
    });

    expect(remove).toHaveBeenCalledWith(
      expect.stringContaining("update-guardrail"),
      expect.objectContaining({ data: { name: "input-validation" } }),
    );
  });
});

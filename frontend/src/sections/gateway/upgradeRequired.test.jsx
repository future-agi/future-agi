import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import axios from "src/utils/axios";
import { handleError } from "src/utils/queryErrorHandler";
import { catalogEntry } from "./guardrails/catalog";
import { useRuleActions } from "./guardrails/hooks/useRuleActions";
import { useConfigPatch } from "./hooks/useConfigPatch";
import {
  useActivateOrgConfig,
  useCreateOrgConfig,
} from "./providers/hooks/useOrgConfig";

// The real shared client, its interceptors and the app-wide error handler run
// here: only the network answer is given. So a second toast from any of them
// is seen.
const { snack } = vi.hoisted(() => ({ snack: vi.fn() }));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: snack,
}));

const refusal = (message, code, extra = {}) => ({
  status: false,
  type: "entitlement_error",
  code,
  message,
  detail: message,
  error: { code, message, detail: {} },
  result: message,
  upgrade_required: true,
  ...extra,
});

function wrapper({ children }) {
  const client = new QueryClient({
    mutationCache: new MutationCache({ onError: handleError }),
    defaultOptions: { mutations: { retry: false }, queries: { retry: false } },
  });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}
wrapper.propTypes = { children: PropTypes.node };

const patch = (section) => ({
  gatewayId: "gw-1",
  patch: { [section]: { enabled: true } },
  saved: { version: 3 },
});
const mutate = (useHook, input) => () => {
  const { result } = renderHook(() => useHook(), { wrapper });
  act(() => result.current.mutate(input));
};
const RULES = {
  rules: [{ name: "futureagi-eval", enabled: false, action: "block" }],
};
const rule = (run) => () => {
  const { result } = renderHook(
    () => useRuleActions({ gatewayId: "gw-1", saved: RULES }),
    { wrapper },
  );
  act(() => {
    run(result.current).catch(() => {});
  });
};

const PLACES = [
  ["data masking", mutate(useConfigPatch, patch("privacy"))],
  ["audit export", mutate(useConfigPatch, patch("audit"))],
  ["the guardrail settings", mutate(useConfigPatch, patch("guardrails"))],
  [
    "a guardrail toggle",
    rule((actions) =>
      actions.toggleRule(
        { id: "futureagi-eval", ruleName: "futureagi-eval", label: "Protect" },
        true,
      ),
    ),
  ],
  [
    "a guardrail edit",
    rule((actions) =>
      actions.saveRule({
        catalogName: "futureagi-eval",
        meta: catalogEntry("futureagi-eval"),
        check: RULES.rules[0],
        form: { enabled: true, action: "block", threshold: 0.5, fields: {} },
      }),
    ),
  ],
  ["a rollback", mutate(useActivateOrgConfig, "cfg-1")],
  ["a full config save", mutate(useCreateOrgConfig, { routing: {} })],
];

const PROTECT_PLAN = "Protect isn't included in your plan.";
const WORDS = [
  [
    "a cloud plan that can be added",
    refusal(
      "Data Masking isn't included in your plan.",
      "PLAN_FEATURE_MISSING",
      { upgrade_cta: { text: "Add Security Pack", plan: "business" } },
    ),
    "Data Masking isn't included in your plan. Add Security Pack to use it.",
  ],
  [
    "a cloud plan the server can't name",
    refusal(PROTECT_PLAN, "PLAN_FEATURE_MISSING"),
    `${PROTECT_PLAN} Talk to us about a plan that includes it.`,
  ],
  [
    "no license",
    refusal(
      "Audit Logs needs an Enterprise license that includes it.",
      "LICENSE_MISSING",
    ),
    "Audit Logs needs an Enterprise license that includes it.",
  ],
  [
    "the open source build",
    refusal("Protect is not available.", "EE_CODE_UNAVAILABLE"),
    "Protect is not available. It needs the Enterprise Edition and an Enterprise license.",
  ],
];

describe("a gateway save refused for a missing plan or license", () => {
  const { adapter } = axios.defaults;
  let answer;
  let posts;

  beforeEach(() => {
    snack.mockReset();
    posts = 0;
    axios.defaults.adapter = async (config) => {
      posts += 1;
      const response = {
        status: 402,
        statusText: "",
        data: answer,
        headers: {},
        config,
      };
      throw Object.assign(new Error("402"), {
        isAxiosError: true,
        config,
        response,
      });
    };
  });
  afterEach(() => {
    axios.defaults.adapter = adapter;
  });

  describe.each(PLACES)("%s", (_place, save) => {
    it.each(WORDS)(
      "says once what is needed: %s",
      async (_why, body, words) => {
        answer = body;
        save();
        await waitFor(() => expect(snack).toHaveBeenCalled(), {
          timeout: 10_000,
        });
        await act(() => new Promise((resolve) => setTimeout(resolve, 0)));
        expect(posts).toBe(1);
        expect(snack.mock.calls).toEqual([[words, { variant: "error" }]]);
      },
    );
  });
});

import React from "react";
import { act, renderHook } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { describe, expect, it } from "vitest";
import PropTypes from "prop-types";
import { buildFilterParams } from "./hooks/useRequestLogs";
import useFilters from "./hooks/useFilters";
import {
  AGENT_BILLING_FILTER_PARAMS,
  EMPTY_AGENT_BILLING_FILTERS,
  agentBillingParams,
  readAgentBillingFilters,
  withRequiredStart,
  writeAgentBillingFilters,
} from "./explorerFilters";

const V2_FILTERS = {
  billingMode: "managed",
  runId: "run-7",
  agentId: "planner",
  step: "plan,act",
  policyVariant: "candidate",
  errorClass: "rate_limited,timeout",
};

const V2_PARAMS = {
  billing_mode: "managed",
  run_id: "run-7",
  agent_id: "planner",
  step: "plan,act",
  policy_variant: "candidate",
  error_class: "rate_limited,timeout",
};

describe("agent and billing filters", () => {
  it("name the six D1 query params", () => {
    expect(Object.values(AGENT_BILLING_FILTER_PARAMS).sort()).toEqual(
      Object.keys(V2_PARAMS).sort(),
    );
  });

  it("serialize into the list API's query params", () => {
    expect(buildFilterParams({ ...V2_FILTERS, model: "gpt-5" })).toEqual({
      ...V2_PARAMS,
      model: "gpt-5",
    });
  });

  it("serialize into the export's query params, and only those", () => {
    expect(agentBillingParams({ ...V2_FILTERS, model: "gpt-5" })).toEqual(
      V2_PARAMS,
    );
    expect(agentBillingParams({ billingMode: "", step: undefined })).toEqual(
      {},
    );
  });

  it("read the panel's values from the URL filters and write them back", () => {
    const local = readAgentBillingFilters(V2_FILTERS);
    expect(local).toEqual({
      billingMode: "managed",
      runId: "run-7",
      agentId: "planner",
      step: ["plan", "act"],
      policyVariant: "candidate",
      errorClass: ["rate_limited", "timeout"],
    });
    expect(writeAgentBillingFilters(local)).toEqual(V2_FILTERS);
  });

  it("write nothing for empty values and trim typed ids", () => {
    expect(readAgentBillingFilters({})).toEqual(EMPTY_AGENT_BILLING_FILTERS);
    expect(writeAgentBillingFilters(EMPTY_AGENT_BILLING_FILTERS)).toEqual({});
    expect(
      writeAgentBillingFilters({
        ...EMPTY_AGENT_BILLING_FILTERS,
        runId: "  run-9 ",
        agentId: "   ",
      }),
    ).toEqual({ runId: "run-9" });
  });
});

describe("useFilters with the agent and billing filters", () => {
  function wrapperAt(url) {
    const Wrapper = ({ children }) => (
      <MemoryRouter initialEntries={[url]}>{children}</MemoryRouter>
    );
    Wrapper.propTypes = { children: PropTypes.node };
    return Wrapper;
  }

  const useFiltersAndSearch = () => ({
    ...useFilters(),
    search: useLocation().search,
  });

  it("writes them to the URL in snake_case", () => {
    const { result } = renderHook(useFiltersAndSearch, {
      wrapper: wrapperAt("/dashboard/gateway/logs"),
    });
    act(() => result.current.setFilters(V2_FILTERS));
    expect(
      Object.fromEntries(new URLSearchParams(result.current.search)),
    ).toEqual(V2_PARAMS);
    expect(result.current.activeFilterCount).toBe(6);
  });

  it("reads them back from a shared URL in camelCase", () => {
    const { result } = renderHook(useFiltersAndSearch, {
      wrapper: wrapperAt(
        `/dashboard/gateway/logs?${new URLSearchParams(V2_PARAMS)}`,
      ),
    });
    expect(result.current.filters).toEqual(V2_FILTERS);
  });

  // The API answers 400 to these without a start time or a run
  // (agentcc/views/request_log.py _apply_fact_filters).
  it("applies a start time a filter needs, where every reader sees it", () => {
    const { result } = renderHook(useFiltersAndSearch, {
      wrapper: wrapperAt("/dashboard/gateway/logs?agent_id=planner"),
    });
    const { startedAfter } = result.current.filters;
    const days = (Date.now() - Date.parse(startedAfter)) / 86400000;
    expect(days).toBeGreaterThanOrEqual(30);
    expect(days).toBeLessThan(30.05);
    expect(buildFilterParams(result.current.filters)).toEqual({
      agent_id: "planner",
      started_after: startedAfter,
    });
  });
});

describe("withRequiredStart", () => {
  const NOW = Date.parse("2026-12-24T10:42:00Z");
  const START = "2026-11-24T10:00:00.000Z";

  it.each([
    [{ agentId: "planner" }],
    [{ step: "plan,act" }],
    [{ policyVariant: "stable", model: "gpt-4o" }],
    [{ errorClass: "timeout" }],
    [{ errorCategory: "budget" }],
    [{ errorCategory: "denied,budget" }],
  ])("starts %o 30 days back, on the hour", (filters) => {
    expect(withRequiredStart(filters, NOW)).toEqual({
      ...filters,
      startedAfter: START,
    });
    // The same within the hour, so opening a request asks for no new list.
    expect(withRequiredStart(filters, NOW + 17 * 60000).startedAfter).toBe(
      START,
    );
  });

  it("counts back from an applied end", () => {
    expect(
      withRequiredStart(
        { step: "plan", startedBefore: "2026-06-30T08:30:00Z" },
        NOW,
      ).startedAfter,
    ).toBe("2026-05-31T08:00:00.000Z");
  });

  it.each([
    [{}],
    [{ model: "gpt-4o" }],
    [{ errorCategory: "denied" }],
    [{ runId: "run-7", step: "plan" }],
    [{ agentId: "planner", startedAfter: "2026-01-01T00:00:00Z" }],
  ])("leaves %o as it is", (filters) => {
    expect(withRequiredStart(filters, NOW)).toBe(filters);
  });
});

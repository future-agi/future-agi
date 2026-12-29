import React from "react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { act, renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import PropTypes from "prop-types";

import {
  QUICK_FILTERS,
  activeQuickFilter,
  appliedFilterChips,
  hiddenQuickFilters,
  withQuickFilter,
} from "./filterChips";
import useFilters from "./hooks/useFilters";
import { requestLogQueryParams } from "./hooks/useRequestLogs";
import { exportParams } from "./exportLogs";

// The Logs page's "Denied" quick filter lists the MCP tool calls the gateway
// refused: it carries error_category=denied in the URL, and the list, the
// volume strip and the export (one shared query) send it as the API's
// error_category param.

const denied = () => QUICK_FILTERS.find((q) => q.label === "Denied");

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

describe("the Denied quick filter", () => {
  it("is offered among the quick filters", () => {
    const quick = denied();
    expect(quick).toBeDefined();
    expect(quick.key).toBe("denied");
    expect(quick.filter).toBeDefined();
  });

  it("is never hidden by the gateway config", () => {
    const hidden = hiddenQuickFilters({
      isLoading: false,
      data: { guardrail_pipeline: { enabled: false } },
    });
    expect(hidden.has("denied")).toBe(false);
  });

  it("sends error_category=denied to the list and the export", () => {
    const filters = withQuickFilter({}, denied());
    expect(requestLogQueryParams(filters)).toEqual(
      expect.objectContaining({ error_category: "denied" }),
    );
    expect(exportParams(filters)).toEqual(
      expect.objectContaining({ error_category: "denied" }),
    );
  });

  it("is the active quick filter once applied, with no extra chip", () => {
    const filters = withQuickFilter({ model: "gpt-4o" }, denied());
    expect(activeQuickFilter(filters)).toBe("denied");
    expect(appliedFilterChips(filters).map((c) => c.key)).toEqual(["model"]);
  });

  it("replaces another quick filter rather than adding to it", () => {
    const errors = QUICK_FILTERS.find((q) => q.key === "errors");
    const filters = withQuickFilter(withQuickFilter({}, errors), denied());
    const params = requestLogQueryParams(filters);
    expect(params.error_category).toBe("denied");
    expect(params.is_error).toBeUndefined();
    const back = withQuickFilter(filters, errors);
    expect(requestLogQueryParams(back).error_category).toBeUndefined();
  });

  it("writes error_category=denied to the URL and reads it back", () => {
    const { result } = renderHook(useFiltersAndSearch, {
      wrapper: wrapperAt("/dashboard/gateway/logs"),
    });
    act(() => result.current.setFilters(withQuickFilter({}, denied())));
    expect(
      Object.fromEntries(new URLSearchParams(result.current.search)),
    ).toEqual({ error_category: "denied" });
    expect(activeQuickFilter(result.current.filters)).toBe("denied");
  });

  it("is active when a shared link carries error_category=denied", () => {
    const { result } = renderHook(useFiltersAndSearch, {
      wrapper: wrapperAt("/dashboard/gateway/logs?error_category=denied"),
    });
    expect(activeQuickFilter(result.current.filters)).toBe("denied");
    expect(requestLogQueryParams(result.current.filters)).toEqual(
      expect.objectContaining({ error_category: "denied" }),
    );
  });
});

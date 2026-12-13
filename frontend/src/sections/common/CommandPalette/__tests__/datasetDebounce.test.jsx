import React from "react";
import PropTypes from "prop-types";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, act } from "@testing-library/react";

const mockUseDevelopDatasetList = vi.fn(() => ({ data: [] }));

vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: (...args) => mockUseDevelopDatasetList(...args),
}));

import { useDatasetCommands } from "../providers";

function Harness({ query }) {
  useDatasetCommands(query, { enabled: true });
  return null;
}

Harness.propTypes = {
  query: PropTypes.string,
};

describe("useDatasetCommands debounce", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    mockUseDevelopDatasetList.mockClear();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("debounces rapid typing so only one final dataset lookup query is sent", () => {
    const { rerender } = render(<Harness query="" />);
    const word = "Notifications";
    for (let i = 1; i <= word.length; i += 1) {
      act(() => {
        vi.advanceTimersByTime(90);
      });
      rerender(<Harness query={word.slice(0, i)} />);
    }

    const searchQueriesBeforeSettle = mockUseDevelopDatasetList.mock.calls
      .map((call) => call[0])
      .filter((q) => typeof q === "string" && q.length >= 2);
    expect(searchQueriesBeforeSettle).toEqual([]);

    act(() => {
      vi.advanceTimersByTime(300);
    });

    const searchQueriesAfterSettle = mockUseDevelopDatasetList.mock.calls
      .map((call) => call[0])
      .filter((q) => typeof q === "string" && q.length >= 2);
    expect(searchQueriesAfterSettle).toEqual(["Notifications"]);
  });
});

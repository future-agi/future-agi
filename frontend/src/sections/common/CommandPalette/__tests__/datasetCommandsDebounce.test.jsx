import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, renderHook } from "@testing-library/react";
import { useDevelopDatasetList } from "src/api/develop/develop-detail";
import { DATASET_LOOKUP_DEBOUNCE_MS, useDatasetCommands } from "../providers";

vi.mock("src/api/develop/develop-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useDevelopDatasetList: vi.fn(),
}));

// OME-2096 item 1: typing a command must not send one dataset-name lookup
// per keystroke.
beforeEach(() => {
  vi.useFakeTimers();
  useDevelopDatasetList.mockReturnValue({ data: [] });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
});

const searchedTerms = () =>
  [...new Set(useDevelopDatasetList.mock.calls.map(([term]) => term))].filter(
    Boolean,
  );

describe("palette dataset lookup", () => {
  it("typing 'Notifications' at 90 ms per key asks for one final term", () => {
    const { rerender } = renderHook((q) => useDatasetCommands(q), {
      initialProps: "",
    });
    const word = "Notifications";
    for (let i = 1; i <= word.length; i += 1) {
      rerender(word.slice(0, i));
      act(() => {
        vi.advanceTimersByTime(90);
      });
    }
    expect(searchedTerms()).toEqual([]);
    act(() => {
      vi.advanceTimersByTime(DATASET_LOOKUP_DEBOUNCE_MS);
    });
    expect(searchedTerms()).toEqual([word]);
  });
});

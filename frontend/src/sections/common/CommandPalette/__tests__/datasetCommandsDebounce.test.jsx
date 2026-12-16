import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { DATASET_LOOKUP_DEBOUNCE_MS, useDatasetCommands } from "../providers";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: vi.fn(),
    },
  };
});

// Typing a command must not send one dataset-name lookup
// per keystroke, and superseded lookups carry React Query's AbortSignal.
describe("palette dataset lookup", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    axios.get.mockResolvedValue({ data: { result: { datasets: [] } } });
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  const makeWrapper = () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    function Wrapper({ children }) {
      return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
    }
    Wrapper.propTypes = { children: PropTypes.node };
    return Wrapper;
  };

  it("typing 'Notifications' at 90 ms per key asks for one final term with an AbortSignal", async () => {
    const { rerender } = renderHook((q) => useDatasetCommands(q), {
      initialProps: "",
      wrapper: makeWrapper(),
    });
    axios.get.mockClear();

    const word = "Notifications";
    for (let i = 1; i <= word.length; i += 1) {
      rerender(word.slice(0, i));
      act(() => {
        vi.advanceTimersByTime(90);
      });
    }
    expect(axios.get).not.toHaveBeenCalled();

    act(() => {
      vi.advanceTimersByTime(DATASET_LOOKUP_DEBOUNCE_MS);
    });
    vi.useRealTimers();

    await waitFor(() => {
      expect(axios.get).toHaveBeenCalledTimes(1);
    });
    const [, config] = axios.get.mock.calls[0];
    expect(config.params).toEqual({ search_text: word });
    expect(config.signal).toBeInstanceOf(AbortSignal);
  });
});

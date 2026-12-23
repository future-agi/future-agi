import React from "react";
import { render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import UserSummaryCardsSection from "../UserSummaryCardsSection";

const mockPost = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: {
    post: (...args) => mockPost(...args),
  },
  endpoints: {
    project: {
      getUserMetrics: () => "/tracer/project/get_user_metrics/",
    },
  },
}));

vi.mock("src/routes/hooks/use-url-state", () => ({
  useUrlState: (key, defaultValue) => {
    if (key === "projectId") return ["proj-1", vi.fn()];
    if (key === "endUserId") return ["user-1", vi.fn()];
    return [defaultValue, vi.fn()];
  },
}));

vi.mock("../UserHeaderCard", () => ({
  default: ({ title, value }) => (
    <div data-testid="user-header-card">
      {title}: {value}
    </div>
  ),
}));

const renderWithQueryClient = (ui) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>,
  );
};

describe("UserSummaryCardsSection last_active header propagation", () => {
  const originalResizeObserver = globalThis.ResizeObserver;

  beforeEach(() => {
    mockPost.mockReset();
    globalThis.ResizeObserver = class {
      observe() {}
      disconnect() {}
    };
  });

  afterEach(() => {
    globalThis.ResizeObserver = originalResizeObserver;
  });

  it("parses last_active from get_user_metrics and passes the Date to setLastActiveDate", async () => {
    const iso = "2026-12-20T14:30:00Z";
    mockPost.mockResolvedValueOnce({
      data: {
        result: [
          {
            last_active: iso,
            active_days: 5,
            total_tokens: 1200,
          },
        ],
      },
    });
    const setLastActiveDate = vi.fn();

    renderWithQueryClient(
      <UserSummaryCardsSection setLastActiveDate={setLastActiveDate} />,
    );

    await waitFor(() => {
      const lastCall = setLastActiveDate.mock.calls.at(-1)?.[0];
      expect(lastCall).toBeInstanceOf(Date);
      expect(lastCall.toISOString()).toBe("2026-12-20T14:30:00.000Z");
    });
  });

  it("passes null when last_active is absent or unparseable", async () => {
    mockPost.mockResolvedValueOnce({
      data: {
        result: [{ last_active: "not-a-date", active_days: 2 }],
      },
    });
    const setLastActiveDate = vi.fn();

    renderWithQueryClient(
      <UserSummaryCardsSection setLastActiveDate={setLastActiveDate} />,
    );

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledTimes(1);
    });
    expect(setLastActiveDate.mock.calls.at(-1)?.[0]).toBeNull();
  });
});

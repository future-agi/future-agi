import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const mockGet = vi.fn();
const mockPost = vi.fn();

// Keep the real endpoints so the URLs are the genuine ones.
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      get: (...args) => mockGet(...args),
      post: (...args) => mockPost(...args),
    },
  };
});

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ executionId: "ex-1" }),
}));

const { endpoints } = await import("src/utils/axios");
const { default: CriticalIssues } = await import("./CriticalIssues");
const { FAILED_MESSAGE, NOT_ANALYSED_MESSAGE } = await import(
  "./criticalIssueStatus"
);

const SUMMARY_URL = endpoints.testExecutions.criticalIssue("ex-1");
// The page polls a running summary every 5 s; this is a little longer.
const ONE_POLL_MS = 5500;
const STORED = {
  "eval-1": [
    {
      kind: "failure",
      theme: "The agent skips identity checks",
      guidance: "Ask for the account number first",
      confidence: "high",
    },
  ],
};

const answerWith = (result) => {
  mockGet.mockImplementation((url) =>
    Promise.resolve(
      url === SUMMARY_URL
        ? { data: { result } }
        : // The run's KPIs: enough calls for the pane to read the summary.
          { data: { total_calls: 10 } },
    ),
  );
};

const summaryReads = () =>
  mockGet.mock.calls.filter(([url]) => url === SUMMARY_URL).length;

const renderPane = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <CriticalIssues mode="simulate" />
    </QueryClientProvider>,
  );
};

const waitOnePoll = () =>
  new Promise((resolve) => setTimeout(resolve, ONE_POLL_MS));

beforeEach(() => {
  mockGet.mockReset();
  mockPost.mockReset();
});

describe("A simulation run's critical issues", () => {
  it.each(["not_requested", "pending"])(
    "a summary nobody asked for (%s) says so, does not wait and is not read again",
    async (status) => {
      answerWith({ response: null, status });
      renderPane();

      expect(
        await screen.findByText(NOT_ANALYSED_MESSAGE, { exact: true }),
      ).toBeInTheDocument();
      expect(
        screen.queryByText(/Digging for critical issues/),
      ).not.toBeInTheDocument();

      await waitOnePoll();
      expect(summaryReads()).toBe(1);
      expect(mockPost).not.toHaveBeenCalled();
    },
    15000,
  );

  it("a summary someone asked for waits and is read again", async () => {
    answerWith({ response: null, status: "running" });
    renderPane();

    expect(
      await screen.findByText(/Digging for critical issues/),
    ).toBeInTheDocument();
    await waitFor(() => expect(summaryReads()).toBeGreaterThan(1), {
      timeout: ONE_POLL_MS + 2000,
    });
    expect(mockPost).not.toHaveBeenCalled();
  }, 15000);

  it("a failed summary with nothing stored says it failed, and is not read again", async () => {
    answerWith({ response: null, status: "failed" });
    renderPane();

    expect(
      await screen.findByText(FAILED_MESSAGE, { exact: true }),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Digging for critical issues/),
    ).not.toBeInTheDocument();

    await waitOnePoll();
    expect(summaryReads()).toBe(1);
    expect(mockPost).not.toHaveBeenCalled();
  }, 15000);

  it("a failed remake keeps showing the stored issues, says it failed, and is not read again", async () => {
    answerWith({
      response: STORED,
      status: "failed",
      last_updated: "2026-12-01T10:00:00Z",
    });
    renderPane();

    expect(
      await screen.findByText("The agent skips identity checks"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(FAILED_MESSAGE, { exact: true }),
    ).toBeInTheDocument();

    await waitOnePoll();
    expect(summaryReads()).toBe(1);
  }, 15000);
});

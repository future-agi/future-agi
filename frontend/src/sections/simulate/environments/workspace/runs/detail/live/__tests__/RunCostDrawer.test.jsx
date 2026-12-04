import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createElement } from "react";
import PropTypes from "prop-types";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
} from "src/api/simulate-environments/__mocks__/liveView";
import {
  RUN_COST_NOT_IN_TOTAL_STATUS,
  RUN_COST_STATE,
} from "src/api/simulate-environments/runCost";
import { sumByActionCredits } from "../runCost.constants";
import RunCostDrawer from "../RunCostDrawer";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      get: vi.fn(),
    },
  };
});

const axios = (await import("src/utils/axios")).default;
const clone = (value) => JSON.parse(JSON.stringify(value));
const theme = createTheme({ palette: palette("light"), typography });

function renderDrawer(props, queryClient) {
  function Wrapper({ children }) {
    return createElement(
      QueryClientProvider,
      { client: queryClient },
      createElement(ThemeProvider, { theme }, children),
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };

  return render(
    createElement(RunCostDrawer, {
      open: true,
      onClose: vi.fn(),
      runLabel: "Run 3",
      ...props,
    }),
    { wrapper: Wrapper },
  );
}

describe("RunCostDrawer (F19, D5, T22)", () => {
  let queryClient;

  beforeEach(() => {
    axios.get.mockReset();
    queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
  });

  afterEach(() => {
    queryClient.clear();
  });

  it("T22: renders provisional state, by-action summing to total, not_in_total in USD dollars, and history with zero estimate or cap UI (D5)", () => {
    const cost = clone(LIVE_VIEW_FIXTURES.costProvisional);
    renderDrawer({ cost }, queryClient);

    expect(screen.getByText("Cost · Run 3")).toBeInTheDocument();
    expect(screen.getByTestId("run-cost-drawer-total")).toHaveTextContent(
      "14.5 credits",
    );
    expect(screen.getByTestId("run-cost-state-badge")).toHaveTextContent(
      "Provisional",
    );
    expect(screen.getByTestId("run-cost-final-reason")).toHaveTextContent(
      "Waiting for usage seal after sandbox cleanup.",
    );

    const byActionSection = screen.getByTestId("run-cost-by-action");
    expect(
      within(byActionSection).getByText("Voice calls"),
    ).toBeInTheDocument();
    expect(within(byActionSection).getByText("52 min")).toBeInTheDocument();
    expect(within(byActionSection).getByText("0.25 / min")).toBeInTheDocument();
    expect(within(byActionSection).getByText("90%")).toBeInTheDocument();
    expect(
      within(byActionSection).getByText("Evaluations"),
    ).toBeInTheDocument();
    expect(within(byActionSection).getByText("52 trials")).toBeInTheDocument();
    expect(
      within(byActionSection).getByText("0.0288 / trial"),
    ).toBeInTheDocument();
    expect(within(byActionSection).getByText("10%")).toBeInTheDocument();

    expect(sumByActionCredits(cost.by_action)).toBeCloseTo(
      cost.credits_total,
      6,
    );
    expect(
      within(screen.getByTestId("run-cost-by-action-total")).getByText("14.5"),
    ).toBeInTheDocument();

    const notInTotalSection = screen.getByTestId("run-cost-not-in-total");
    expect(
      within(notInTotalSection).getByText(
        "Vapi call minutes (customer account)",
      ),
    ).toBeInTheDocument();
    expect(
      within(notInTotalSection).getByText("Billed by provider · your account"),
    ).toBeInTheDocument();
    expect(within(notInTotalSection).getByText("$52.00")).toBeInTheDocument();

    const historySection = screen.getByTestId("run-cost-history");
    expect(
      within(historySection).getByText("52 trials metered"),
    ).toBeInTheDocument();
    expect(within(historySection).getByText("14.5")).toBeInTheDocument();

    const drawerText = screen.getByTestId("run-cost-drawer").textContent || "";
    expect(drawerText).not.toMatch(/estimate/i);
    expect(drawerText).not.toMatch(/run limit/i);
    expect(drawerText).not.toMatch(/spend cap/i);
    expect(drawerText).not.toMatch(/limit held/i);
    expect(drawerText).not.toMatch(/limit released/i);
    expect(drawerText).not.toMatch(/today.s rates/i);
  });

  it("T22: renders final state, customer-hosted not_in_total items, and multiple history entries", () => {
    const finalCost = {
      credits_total: 314,
      state: RUN_COST_STATE.FINAL,
      final_reason: "Usage sealed and provider usage settled.",
      by_action: [
        {
          action: "text_call",
          quantity: 145000,
          unit: "tokens",
          rate: 0.0016,
          credits: 232,
          share: 0.7389,
        },
        {
          action: "grading",
          quantity: 41,
          unit: "trials",
          rate: 2,
          credits: 82,
          share: 0.2611,
        },
      ],
      not_in_total: [
        {
          item: "Customer host execution",
          status: RUN_COST_NOT_IN_TOTAL_STATUS.CUSTOMER_HOSTED,
          amount: 0,
          currency: null,
        },
        {
          item: "Retell minutes (customer account)",
          status: RUN_COST_NOT_IN_TOTAL_STATUS.PENDING,
          amount: null,
          currency: "USD",
        },
        {
          item: "27 unstarted trials",
          status: RUN_COST_NOT_IN_TOTAL_STATUS.NOT_CHARGED,
          amount: 0,
          currency: null,
        },
      ],
      history: [
        {
          at: "2026-12-04T10:15:30.000Z",
          event: "16 finished trials metered",
          credits: 314,
        },
        {
          at: "2026-12-04T10:25:00.000Z",
          event: "Usage sealed",
          credits: 314,
        },
      ],
    };

    renderDrawer({ cost: finalCost }, queryClient);

    expect(screen.getByTestId("run-cost-drawer-total")).toHaveTextContent(
      "314 credits",
    );
    expect(screen.getByTestId("run-cost-state-badge")).toHaveTextContent(
      "Final",
    );
    expect(screen.getByTestId("run-cost-final-reason")).toHaveTextContent(
      "Usage sealed and provider usage settled.",
    );
    expect(screen.getByText("145K tokens")).toBeInTheDocument();
    expect(screen.getByText("Your host · not charged")).toBeInTheDocument();
    expect(screen.getByText("Pending provider report")).toBeInTheDocument();
    expect(screen.getByText("Not charged")).toBeInTheDocument();
    expect(screen.getByText("Usage sealed")).toBeInTheDocument();
  });

  it("fetches run cost via useRunCost when opened without a cost prop and skips fetch when closed", async () => {
    const payload = clone(LIVE_VIEW_FIXTURES.costProvisional);
    axios.get.mockResolvedValueOnce({ data: payload });

    renderDrawer(
      { open: false, executionId: LIVE_VIEW_IDS.testExecutionId },
      queryClient,
    );
    expect(axios.get).not.toHaveBeenCalled();

    renderDrawer(
      { open: true, executionId: LIVE_VIEW_IDS.testExecutionId },
      queryClient,
    );

    await waitFor(() =>
      expect(screen.getByTestId("run-cost-drawer-total")).toHaveTextContent(
        "14.5 credits",
      ),
    );
    expect(axios.get).toHaveBeenCalledWith(
      `/simulate/v3/test-executions/${LIVE_VIEW_IDS.testExecutionId}/cost/`,
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
  });

  it("shows manual Refresh for provisional cost and hides it when final", () => {
    const onRefresh = vi.fn();
    const provisional = clone(LIVE_VIEW_FIXTURES.costProvisional);
    const { rerender } = renderDrawer(
      { cost: provisional, onRefresh },
      queryClient,
    );

    const refreshButton = screen.getByTestId("run-cost-refresh-button");
    fireEvent.click(refreshButton);
    expect(onRefresh).toHaveBeenCalledTimes(1);

    rerender(
      createElement(RunCostDrawer, {
        open: true,
        onClose: vi.fn(),
        runLabel: "Run 3",
        cost: { ...provisional, state: RUN_COST_STATE.FINAL },
        onRefresh,
      }),
    );
    expect(screen.queryByTestId("run-cost-refresh-button")).toBeNull();
  });

  it("renders loading and empty states cleanly", () => {
    const { rerender } = renderDrawer(
      { cost: null, isLoading: true },
      queryClient,
    );
    expect(screen.getByTestId("run-cost-drawer-loading")).toBeInTheDocument();

    rerender(
      createElement(RunCostDrawer, {
        open: true,
        onClose: vi.fn(),
        runLabel: "Run 3",
        cost: null,
        isLoading: false,
      }),
    );
    expect(screen.getByText("No cost data yet")).toBeInTheDocument();
  });

  it("renders error state with retry and triggers onClose from close button", () => {
    const onClose = vi.fn();
    const onRetry = vi.fn();

    renderDrawer(
      {
        cost: null,
        isError: true,
        onClose,
        onRetry,
      },
      queryClient,
    );

    expect(screen.getByText("Couldn’t load run cost")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});

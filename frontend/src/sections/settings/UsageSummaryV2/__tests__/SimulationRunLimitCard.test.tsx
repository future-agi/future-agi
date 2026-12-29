import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import SimulationRunLimitCard from "../SimulationRunLimitCard";

const mockGet = vi.fn();
const mockPut = vi.fn();
const mockEnqueueSnackbar = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args: unknown[]) => mockGet(...args),
    put: (...args: unknown[]) => mockPut(...args),
  },
}));

vi.mock("notistack", async (orig) => ({
  ...(await orig()),
  enqueueSnackbar: (...args: unknown[]) => mockEnqueueSnackbar(...args),
}));

function renderCard() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <SimulationRunLimitCard />
    </QueryClientProvider>,
  );
}

describe("SimulationRunLimitCard", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("allows admins to view, validate, save, and clear Max credits per run", async () => {
    mockGet.mockResolvedValueOnce({
      data: {
        max_run_credits: 5000,
        updated_at: "2026-12-04T10:00:00Z",
        can_edit: true,
        billing_active: true,
      },
    });
    mockPut.mockResolvedValueOnce({
      data: {
        max_run_credits: 2500,
        updated_at: "2026-12-04T10:05:00Z",
        can_edit: true,
        billing_active: true,
      },
    });

    const user = userEvent.setup();
    renderCard();

    expect(await screen.findByText("Max credits per run")).toBeInTheDocument();
    expect(
      screen.getByText(
        /The most one environment run or voice simulation can use at standard rates\./,
      ),
    ).toBeInTheDocument();
    // A server that does not say for which runs it holds the limit yet.
    expect(
      screen.getByText(
        "Text simulations outside an environment are not limited.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/list rates?/i)).toBeNull();
    expect(
      screen.getByText("Members can lower a run's limit, never raise it."),
    ).toBeInTheDocument();

    const input = screen.getByTestId("run-policy-max-credits-input");
    const saveBtn = screen.getByTestId("run-policy-save-btn");
    expect(input).toHaveValue("5000");
    expect(saveBtn).toBeDisabled();

    await user.clear(input);
    await user.type(input, "0");
    expect(screen.getByTestId("run-policy-error")).toHaveTextContent(
      "Enter at least 0.01 credits.",
    );
    expect(saveBtn).toBeDisabled();

    await user.clear(input);
    await user.type(input, "2500");
    expect(saveBtn).toBeEnabled();
    await user.click(saveBtn);

    await waitFor(() =>
      expect(mockPut).toHaveBeenCalledWith("/simulate/api/run-policy/", {
        max_run_credits: 2500,
      }),
    );
    expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
      "Max credits per run set to 2,500",
      { variant: "success" },
    );
  });

  it.each([
    [
      ["environment", "voice"],
      "The most one environment run or voice simulation can use at standard rates. Leave empty for no workspace limit.",
      "Text simulations outside an environment are not limited.",
    ],
    [
      ["environment"],
      "The most one environment run can use at standard rates. Leave empty for no workspace limit.",
      "Voice and text simulations outside an environment can go over it.",
    ],
    [
      ["environment", "voice", "text"],
      "The most one environment run, voice simulation or text simulation can use at standard rates. Leave empty for no workspace limit.",
      null,
    ],
  ])(
    "says for which runs the server holds the limit: %j",
    async (limitedRuns, holds, doesNotHold) => {
      mockGet.mockResolvedValueOnce({
        data: {
          max_run_credits: 5,
          updated_at: null,
          can_edit: true,
          billing_active: true,
          limited_runs: limitedRuns,
        },
      });
      renderCard();
      expect(await screen.findByText(holds as string)).toBeInTheDocument();
      if (doesNotHold) {
        expect(screen.getByText(doesNotHold as string)).toBeInTheDocument();
      } else {
        expect(screen.queryByText(/outside an environment/)).toBeNull();
      }
    },
  );

  it("reads a stored limit sent as decimal text and saves a limit with cents", async () => {
    // Stored limits are decimals; the API can send them as "130.00".
    mockGet.mockResolvedValueOnce({
      data: {
        max_run_credits: "130.00",
        updated_at: "2026-12-04T10:00:00Z",
        can_edit: true,
        billing_active: true,
      },
    });
    mockPut.mockResolvedValueOnce({
      data: {
        max_run_credits: "12.50",
        updated_at: "2026-12-04T10:05:00Z",
        can_edit: true,
        billing_active: true,
      },
    });

    const user = userEvent.setup();
    renderCard();

    const input = await screen.findByTestId("run-policy-max-credits-input");
    const saveBtn = screen.getByTestId("run-policy-save-btn");
    expect(input).toHaveValue("130");
    expect(screen.queryByTestId("run-policy-error")).toBeNull();
    expect(saveBtn).toBeDisabled();

    await user.clear(input);
    await user.type(input, "1.234");
    expect(screen.getByTestId("run-policy-error")).toHaveTextContent(
      "Use at most 2 decimal places.",
    );
    expect(saveBtn).toBeDisabled();

    await user.clear(input);
    await user.type(input, "12.5");
    expect(screen.queryByTestId("run-policy-error")).toBeNull();
    await user.click(saveBtn);

    await waitFor(() =>
      expect(mockPut).toHaveBeenCalledWith("/simulate/api/run-policy/", {
        max_run_credits: 12.5,
      }),
    );
    expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
      "Max credits per run set to 12.5",
      { variant: "success" },
    );
  });

  it("shows members a decimal-text limit at $1 per credit", async () => {
    mockGet.mockResolvedValueOnce({
      data: {
        max_run_credits: "1500.00",
        updated_at: "2026-12-04T10:00:00Z",
        can_edit: false,
        billing_active: true,
      },
    });

    renderCard();

    expect(
      await screen.findByTestId("run-policy-readonly-value"),
    ).toHaveTextContent("1,500 credits ($1/credit)");
  });

  it("renders read-only value for workspace members with no save controls", async () => {
    mockGet.mockResolvedValueOnce({
      data: {
        max_run_credits: 3000,
        updated_at: "2026-12-04T10:00:00Z",
        can_edit: false,
        billing_active: true,
      },
    });

    renderCard();

    expect(
      await screen.findByTestId("run-policy-readonly-value"),
    ).toHaveTextContent("3,000 credits");
    expect(
      screen.queryByTestId("run-policy-max-credits-input"),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("run-policy-save-btn")).not.toBeInTheDocument();
  });

  it("hides completely when billing_active is false (OSS / self-hosted)", async () => {
    mockGet.mockResolvedValueOnce({
      data: {
        max_run_credits: null,
        updated_at: null,
        can_edit: true,
        billing_active: false,
      },
    });

    const { container } = renderCard();
    await waitFor(() => expect(mockGet).toHaveBeenCalled());
    await waitFor(() =>
      expect(
        screen.queryByTestId("simulation-run-limit-card"),
      ).not.toBeInTheDocument(),
    );
    expect(container.querySelector("[data-testid]")).toBeNull();
  });

  it("shows distinct validation messages and the dollar equivalent beside the credits field", async () => {
    mockGet.mockResolvedValueOnce({
      data: {
        max_run_credits: null,
        updated_at: null,
        can_edit: true,
        billing_active: true,
      },
    });
    const user = userEvent.setup();
    renderCard();

    const input = await screen.findByTestId("run-policy-max-credits-input");
    expect(screen.getByTestId("run-policy-usd-equivalent")).toHaveTextContent(
      "1 credit = $1",
    );

    await user.type(input, "abc");
    expect(screen.getByTestId("run-policy-error")).toHaveTextContent(
      "Enter a valid number of credits.",
    );

    await user.clear(input);
    await user.type(input, "1.234");
    expect(screen.getByTestId("run-policy-error")).toHaveTextContent(
      "Use at most 2 decimal places.",
    );

    await user.clear(input);
    await user.type(input, "9999999999");
    expect(screen.getByTestId("run-policy-error")).toHaveTextContent(
      "Enter 2,147,483,647 credits or less.",
    );

    await user.clear(input);
    await user.type(input, "250");
    expect(screen.queryByTestId("run-policy-error")).toBeNull();
    expect(screen.getByTestId("run-policy-usd-equivalent")).toHaveTextContent(
      "≈ $250.00 (1 credit = $1)",
    );
  });
});

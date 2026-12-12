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
      screen.getByText("Members can lower a run's limit, never raise it."),
    ).toBeInTheDocument();

    const input = screen.getByTestId("run-policy-max-credits-input");
    const saveBtn = screen.getByTestId("run-policy-save-btn");
    expect(input).toHaveValue("5000");
    expect(screen.getByTestId("run-policy-usd-equivalent")).toHaveTextContent(
      "$50.00 ($0.01 per credit)",
    );
    expect(saveBtn).toBeDisabled();

    await user.clear(input);
    await user.type(input, "0");
    expect(screen.getByTestId("run-policy-error")).toHaveTextContent(
      /whole number of credits/,
    );
    expect(saveBtn).toBeDisabled();

    await user.clear(input);
    await user.type(input, "1");
    expect(screen.getByTestId("run-policy-usd-equivalent")).toHaveTextContent(
      "$0.01 ($0.01 per credit)",
    );

    await user.clear(input);
    await user.type(input, "2500");
    expect(screen.getByTestId("run-policy-usd-equivalent")).toHaveTextContent(
      "$25.00 ($0.01 per credit)",
    );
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
});

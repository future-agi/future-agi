import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { enqueueSnackbar } from "notistack";
import SpendLimitCard from "../SpendLimitCard";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  put: vi.fn(),
  orgLevel: 15,
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: mocks.orgLevel }),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mocks.get(...args),
    put: (...args) => mocks.put(...args),
  },
  endpoints: {
    settings: { v2: { deploymentInfo: "/usage/v2/deployment-info/" } },
  },
}));

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    enqueueSnackbar: vi.fn(),
  };
});

function renderCard() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
  const view = render(
    <QueryClientProvider client={queryClient}>
      <SpendLimitCard />
    </QueryClientProvider>,
  );
  return { ...view, queryClient, invalidateSpy };
}

describe("SpendLimitCard", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.orgLevel = 15;
  });

  it("allows clearing an existing monthly spend limit by emptying the field and saving", async () => {
    mocks.get.mockResolvedValue({
      data: { result: { hard_cap_usd: 500, alert_thresholds: [50, 80, 100] } },
    });
    mocks.put.mockResolvedValue({
      data: { result: { hard_cap_usd: null, alert_thresholds: [50, 80, 100] } },
    });

    const { invalidateSpy } = renderCard();

    const input = await screen.findByLabelText("Monthly hard cap (USD)");
    expect(input).toHaveValue("500");

    fireEvent.change(input, { target: { value: "" } });
    const saveBtn = screen.getByRole("button", { name: /Save spend limit/i });
    expect(saveBtn).toBeEnabled();

    fireEvent.click(saveBtn);

    await waitFor(() => {
      expect(mocks.put).toHaveBeenCalledWith("/usage/v2/spend-limit/", {
        hard_cap_usd: null,
      });
    });

    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["v2-spend-limit"],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["v2-budgets"],
    });
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Monthly spend limit removed",
      { variant: "success" },
    );
  });

  it("provides a Remove limit button when a limit is set and invalidates v2-budgets", async () => {
    mocks.get.mockResolvedValue({
      data: { result: { hard_cap_usd: 250, alert_thresholds: [80] } },
    });
    mocks.put.mockResolvedValue({
      data: { result: { hard_cap_usd: null, alert_thresholds: [80] } },
    });

    const { invalidateSpy } = renderCard();

    const removeBtn = await screen.findByRole("button", {
      name: /Remove limit/i,
    });
    fireEvent.click(removeBtn);

    await waitFor(() => {
      expect(mocks.put).toHaveBeenCalledWith("/usage/v2/spend-limit/", {
        hard_cap_usd: null,
      });
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["v2-budgets"],
    });
  });

  it("keeps Save disabled and hides Remove limit when no limit is set and input is empty", async () => {
    mocks.get.mockResolvedValue({
      data: { result: { hard_cap_usd: null, alert_thresholds: [] } },
    });

    renderCard();

    const input = await screen.findByLabelText("Monthly hard cap (USD)");
    expect(input).toHaveValue("");
    expect(
      screen.getByRole("button", { name: /Save spend limit/i }),
    ).toBeDisabled();
    expect(
      screen.queryByRole("button", { name: /Remove limit/i }),
    ).not.toBeInTheDocument();
  });

  it("invalidates v2-budgets immediately after saving a new spend limit", async () => {
    mocks.get.mockResolvedValue({
      data: { result: { hard_cap_usd: null, alert_thresholds: [] } },
    });
    mocks.put.mockResolvedValue({
      data: { result: { hard_cap_usd: 750, alert_thresholds: [] } },
    });

    const { invalidateSpy } = renderCard();

    const input = await screen.findByLabelText("Monthly hard cap (USD)");
    fireEvent.change(input, { target: { value: "750" } });
    fireEvent.click(screen.getByRole("button", { name: /Save spend limit/i }));

    await waitFor(() => {
      expect(mocks.put).toHaveBeenCalledWith("/usage/v2/spend-limit/", {
        hard_cap_usd: 750,
      });
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["v2-spend-limit"],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["v2-budgets"],
    });
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Monthly spend limit updated",
      { variant: "success" },
    );
  });

  const usual = { hard_cap_usd: null, alert_thresholds: [50, 80, 100] };

  it("names the early warnings of the saved limit", async () => {
    mocks.get.mockResolvedValue({
      data: {
        result: {
          hard_cap_usd: 40,
          alert_thresholds: [50, 80, 100],
          default: usual,
        },
      },
    });

    renderCard();

    expect(
      await screen.findByText(
        "Early warnings are set at 50% and 80% of this limit.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Warn at/ })).toBeNull();
  });

  const noWarning = {
    hard_cap_usd: 40,
    alert_thresholds: [100],
    default: usual,
  };

  it("adds the usual warnings and keeps an amount that changed after the page was read", async () => {
    mocks.get.mockResolvedValueOnce({ data: { result: noWarning } });
    renderCard();
    const button = await screen.findByRole("button", {
      name: "Warn at 50% and 80%",
    });
    expect(
      screen.getByText("No early warning is set for this limit."),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Monthly hard cap (USD)")).toHaveValue("40");

    // Somebody raised the limit meanwhile. The server keeps what is left out.
    const raised = { ...noWarning, hard_cap_usd: 100 };
    mocks.get.mockResolvedValue({
      data: { result: { ...raised, alert_thresholds: [50, 80, 100] } },
    });
    mocks.put.mockImplementation(async (_, body) => ({
      data: { result: { ...raised, ...body } },
    }));
    fireEvent.click(button);

    expect(
      await screen.findByText(
        "Early warnings are set at 50% and 80% of this limit.",
      ),
    ).toBeInTheDocument();
    expect(mocks.put.mock.calls).toEqual([
      ["/usage/v2/spend-limit/", { alert_thresholds: [50, 80, 100] }],
    ]);
    expect(screen.getByLabelText("Monthly hard cap (USD)")).toHaveValue("100");
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Monthly spend limit updated",
      { variant: "success" },
    );
  });

  it("shows that the limit is gone when somebody removed it meanwhile", async () => {
    mocks.get.mockResolvedValueOnce({ data: { result: noWarning } });
    const { invalidateSpy } = renderCard();
    const button = await screen.findByRole("button", { name: /^Warn at/ });

    mocks.get.mockResolvedValue({
      data: {
        result: { hard_cap_usd: null, alert_thresholds: [], default: usual },
      },
    });
    mocks.put.mockRejectedValue({
      response: { data: { result: "Set a hard cap first." } },
    });
    fireEvent.click(button);

    expect(await screen.findByText("Set a hard cap first.")).toBeVisible();
    await waitFor(() =>
      expect(screen.getByLabelText("Monthly hard cap (USD)")).toHaveValue(""),
    );
    expect(screen.queryByText(/early warning/i)).toBeNull();
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["v2-budgets"] });
  });

  it("keeps the card and the reason when the limit cannot be read again", async () => {
    mocks.get.mockResolvedValueOnce({ data: { result: noWarning } });
    renderCard();
    const button = await screen.findByRole("button", { name: /^Warn at/ });

    mocks.get.mockRejectedValue(new Error("offline"));
    mocks.put.mockRejectedValue(new Error("Service unavailable"));
    fireEvent.click(button);

    expect(await screen.findByText("Service unavailable")).toBeVisible();
    await waitFor(() => expect(mocks.get.mock.calls.length).toBeGreaterThan(2));
    expect(screen.getByText("Service unavailable")).toBeVisible();
    expect(screen.getByLabelText("Monthly hard cap (USD)")).toHaveValue("40");
  });

  it("offers a member no button that the server refuses", async () => {
    mocks.orgLevel = 3;
    mocks.get.mockResolvedValue({ data: { result: noWarning } });
    renderCard();

    expect(
      await screen.findByText("No early warning is set for this limit."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Warn at/ })).toBeNull();
  });

  it.each([[[100]], [[50, 80, 100]]])(
    "claims no warning where notices are not sent (%s)",
    async (thresholds) => {
      mocks.get.mockImplementation(async (url) => ({
        data: {
          result: url.includes("deployment-info")
            ? { budget_notices_delivered: false }
            : { ...noWarning, alert_thresholds: thresholds },
        },
      }));
      renderCard();

      await screen.findByLabelText("Monthly hard cap (USD)");
      await waitFor(() =>
        expect(screen.queryByText(/early warning/i)).toBeNull(),
      );
    },
  );

  it.each([
    ["no limit", { hard_cap_usd: null, alert_thresholds: [] }],
    [
      "a contract's cap",
      { hard_cap_usd: 40, alert_thresholds: [], source: "contract" },
    ],
  ])("says nothing about warnings for %s", async (_, limit) => {
    mocks.get.mockResolvedValue({
      data: { result: { ...limit, default: usual } },
    });

    renderCard();

    await screen.findByLabelText("Monthly hard cap (USD)");
    expect(screen.queryByText(/early warning/i)).toBeNull();
  });
});

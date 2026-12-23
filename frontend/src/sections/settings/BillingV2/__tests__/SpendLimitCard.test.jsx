import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { enqueueSnackbar } from "notistack";
import SpendLimitCard from "../SpendLimitCard";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  put: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mocks.get(...args),
    put: (...args) => mocks.put(...args),
  },
  endpoints: {},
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
  });

  it("asks before an emptied field removes the limit", async () => {
    const removed = {
      data: { result: { hard_cap_usd: null, alert_thresholds: [] } },
    };
    mocks.get.mockResolvedValue(removed).mockResolvedValueOnce({
      data: { result: { hard_cap_usd: 500, alert_thresholds: [50, 80, 100] } },
    });
    mocks.put.mockResolvedValue(removed);

    const { invalidateSpy } = renderCard();

    const input = await screen.findByLabelText("Monthly hard cap (USD)");
    expect(input).toHaveValue("500");

    fireEvent.change(input, { target: { value: "" } });
    const saveBtn = screen.getByRole("button", { name: /Save spend limit/i });
    expect(saveBtn).toBeEnabled();

    fireEvent.click(saveBtn);

    const dialog = await screen.findByRole("dialog", {
      name: "Remove the monthly spend limit?",
    });
    expect(dialog).toHaveTextContent(
      "Usage is then no longer paused at $500.00. The warnings at 50% and 80% are removed too.",
    );
    expect(mocks.put).not.toHaveBeenCalled();
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Remove limit" }),
    );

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
    await waitFor(() => expect(input).toHaveFocus());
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
    fireEvent.click(
      within(await screen.findByRole("dialog")).getByRole("button", {
        name: "Remove limit",
      }),
    );

    await waitFor(() => {
      expect(mocks.put).toHaveBeenCalledWith("/usage/v2/spend-limit/", {
        hard_cap_usd: null,
      });
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["v2-budgets"],
    });
  });

  it("keeps the limit when the question is cancelled", async () => {
    mocks.get.mockResolvedValue({
      data: { result: { hard_cap_usd: 250, alert_thresholds: [80, 100] } },
    });

    renderCard();
    const input = await screen.findByLabelText("Monthly hard cap (USD)");
    fireEvent.change(input, { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: "Save spend limit" }));
    fireEvent.click(
      within(await screen.findByRole("dialog")).getByRole("button", {
        name: "Cancel",
      }),
    );

    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(mocks.put).not.toHaveBeenCalled();
    expect(input).toHaveValue("250");
  });

  it("keeps the question open while the removal runs", async () => {
    mocks.get.mockResolvedValue({
      data: { result: { hard_cap_usd: 250, alert_thresholds: [] } },
    });
    let answer;
    mocks.put.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );

    renderCard();
    fireEvent.click(
      await screen.findByRole("button", { name: "Remove limit" }),
    );
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Remove limit" }),
    );
    expect(await within(dialog).findByText("Removing...")).toBeInTheDocument();

    fireEvent.keyDown(dialog, { key: "Escape" });
    expect(within(dialog).getByText("Removing...")).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toBeInTheDocument();

    answer({ data: { result: { hard_cap_usd: null, alert_thresholds: [] } } });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
  });

  it("names the limit that is removed when it changes meanwhile", async () => {
    mocks.get.mockResolvedValue({
      data: { result: { hard_cap_usd: 250, alert_thresholds: [80] } },
    });

    const { queryClient } = renderCard();
    fireEvent.click(
      await screen.findByRole("button", { name: "Remove limit" }),
    );
    expect(await screen.findByRole("dialog")).toHaveTextContent("$250.00");

    act(() => {
      queryClient.setQueryData(["v2-spend-limit"], {
        data: { result: { hard_cap_usd: 900.5, alert_thresholds: [] } },
      });
    });
    await waitFor(() => {
      expect(screen.getByRole("dialog")).toHaveTextContent(
        "Usage is then no longer paused at $900.50.",
      );
    });
  });

  it("does not offer to remove a limit that a contract asks for", async () => {
    mocks.get.mockResolvedValue({
      data: {
        result: {
          hard_cap_usd: 500,
          contract_hard_cap_usd: 500,
          alert_thresholds: [],
        },
      },
    });

    renderCard();
    const input = await screen.findByLabelText("Monthly hard cap (USD)");
    fireEvent.change(input, { target: { value: "" } });
    expect(
      screen.getByRole("button", { name: "Save spend limit" }),
    ).toBeDisabled();
    expect(
      screen.queryByRole("button", { name: "Remove limit" }),
    ).not.toBeInTheDocument();
  });

  it.each([
    ["1e3", "1e3"],
    ["0x64", "0x64"],
    ["150.555", "150.555"],
    ["-5", "-5"],
    ["0", "0"],
    ["a number of 310 digits", "9".repeat(310)],
  ])("does not guess what %s means", async (_name, typed) => {
    mocks.get.mockResolvedValue({
      data: { result: { hard_cap_usd: 250, alert_thresholds: [50, 80] } },
    });

    renderCard();
    fireEvent.change(await screen.findByLabelText("Monthly hard cap (USD)"), {
      target: { value: typed },
    });
    fireEvent.click(screen.getByRole("button", { name: /Save spend limit/i }));

    expect(
      await screen.findByText(
        "Enter the limit in dollars, for example 150 or 150.50.",
      ),
    ).toBeInTheDocument();
    expect(mocks.put).not.toHaveBeenCalled();
  });

  it("shows why the server refused a limit", async () => {
    mocks.get.mockResolvedValue({
      data: { result: { hard_cap_usd: null, alert_thresholds: [] } },
    });
    mocks.put.mockRejectedValue({
      statusCode: 400,
      result: "Too high.",
      message: "Request failed.",
    });

    renderCard();
    fireEvent.change(await screen.findByLabelText("Monthly hard cap (USD)"), {
      target: { value: "2000000" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Save spend limit/i }));

    expect(await screen.findByText("Too high.")).toBeInTheDocument();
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
});

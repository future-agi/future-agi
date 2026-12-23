import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios from "src/utils/axios";
import ConfirmDowngrade from "../ConfirmDowngrade";

vi.mock("src/utils/axios", async (load) => {
  const real = await load();
  return { ...real, default: { get: vi.fn() } };
});

const TO_DEVELOPER = {
  target_plan_display_name: "Developer",
  estimated_charge_today_usd: 0,
  recurring_usd: 0,
  effective_date: "2027-06-12",
  next_renewal_date: null,
};

const renderWindow = (preview = TO_DEVELOPER) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ConfirmDowngrade
        open
        preview={preview}
        onClose={vi.fn()}
        onConfirm={vi.fn()}
      />
    </QueryClientProvider>,
  );

const creditsAre = (available_usd) =>
  axios.get.mockResolvedValue({ data: { result: { available_usd } } });

describe("ConfirmDowngrade", () => {
  beforeEach(() => {
    creditsAre("0");
  });

  it("names the day the plan ends and no charge that will not come", async () => {
    renderWindow();
    const details = await screen.findByTestId("downgrade-preview-details");
    expect(details).toHaveTextContent("Current plan ends2027-06-12");
    expect(details).not.toHaveTextContent(/Next charge|\/mo/);
  });

  it("names the next charge when there is one", async () => {
    renderWindow({
      ...TO_DEVELOPER,
      recurring_usd: 5,
      next_renewal_date: "2027-07-01",
    });
    const details = await screen.findByTestId("downgrade-preview-details");
    expect(details).toHaveTextContent("Next charge date2027-07-01 ($5/mo)");
    expect(details).not.toHaveTextContent("Current plan ends");
  });

  it("says that credits are kept, with the amount", async () => {
    creditsAre("12.5");
    renderWindow();
    expect(
      await screen.findByTestId("downgrade-credits-kept"),
    ).toHaveTextContent("Credits left: $12.50. You keep them on Developer.");
  });

  it.each([
    ["there are none", () => creditsAre("0")],
    [
      "they can't be read",
      () =>
        axios.get.mockImplementation(() => Promise.reject({ statusCode: 403 })),
    ],
  ])("says nothing about credits when %s", async (_label, given) => {
    given();
    renderWindow();
    await screen.findByTestId("downgrade-preview-details");
    await vi.waitFor(() => expect(axios.get).toHaveBeenCalled());
    expect(screen.queryByTestId("downgrade-credits-kept")).toBeNull();
  });
});

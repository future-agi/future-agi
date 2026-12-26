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

const renderWindow = (preview = TO_DEVELOPER, props = {}) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ConfirmDowngrade
        open
        preview={preview}
        {...props}
        onClose={vi.fn()}
        onConfirm={vi.fn()}
      />
    </QueryClientProvider>,
  );

const creditsAre = (available_usd) =>
  axios.get.mockResolvedValue({ data: { result: { available_usd } } });

describe("ConfirmDowngrade", () => {
  beforeEach(() => {
    axios.get.mockReset();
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

  it("says what happens to the credits, without promising today's amount", async () => {
    creditsAre("12.5");
    renderWindow();
    expect(
      await screen.findByTestId("downgrade-credits-kept"),
    ).toHaveTextContent(
      "Credits left today: $12.50. Usage until your plan ends can still use them. What is left then stays yours on Developer.",
    );
  });

  it("asks for the credits when the window opens, not after the preview", async () => {
    renderWindow(null, { previewLoading: true });
    await vi.waitFor(() => expect(axios.get).toHaveBeenCalled());
  });

  it("names an add-on that goes with the plan once", async () => {
    renderWindow({
      ...TO_DEVELOPER,
      removed_addons: [
        { addon: "security_pack", display_name: "Security Pack" },
      ],
      lost_features: [
        "Workspaces: 10 -> 1",
        "Security Pack add-on removed (Not part of Developer)",
      ],
    });

    expect(await screen.findAllByText(/Security Pack/)).toHaveLength(1);
    expect(screen.getByTestId("downgrade-lost-features")).toHaveTextContent(
      /:• Workspaces: 10 -> 1$/,
    );
  });

  it("asks for nothing while the window is closed", () => {
    renderWindow(null, { open: false });
    expect(axios.get).not.toHaveBeenCalled();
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

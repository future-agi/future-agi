import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { createTheme } from "@mui/material/styles";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import {
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { shadows } from "src/theme/shadows";
import { customShadows } from "src/theme/custom-shadows";
import { dsShape } from "src/theme/ds-tokens";
import { componentsOverrides } from "src/theme/overrides";
import { handleError } from "src/utils/queryErrorHandler";
import { usePlansAndAddons } from "src/hooks/use-plans-and-addons";

import PricingPage from "../PricingPage";

const mockGet = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mockGet(...args),
    post: vi.fn(),
    put: vi.fn(),
  },
  endpoints: {
    settings: {
      v2: {
        plansAndAddons: "/usage/v2/plans-and-addons/",
        upgradeToPayg: "/usage/v2/upgrade-to-payg/",
        addAddon: "/usage/v2/add-addon/",
        removeAddon: "/usage/v2/remove-addon/",
        downgradeToFree: "/usage/v2/downgrade-to-free/",
      },
    },
  },
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

const plans = ({ currentPlan = "team", securityPack = false } = {}) => ({
  data: {
    result: {
      current_plan: currentPlan,
      billing_interval: "monthly",
      security_pack_enabled: securityPack,
      pricing: {
        storage: {
          display_name: "Storage",
          display_unit: "GB",
          tiers: [
            { up_to: 50, price_per_unit: 0 },
            { up_to: 500, price_per_unit: 2 },
            { up_to: null, price_per_unit: 1.5 },
          ],
        },
      },
    },
  },
});

const UNAVAILABLE = {
  status: false,
  statusCode: 503,
  result: "Service unavailable",
  message: "Service unavailable",
};

function appTheme(mode = "light") {
  const theme = createTheme({
    palette: palette(mode),
    customShadows: customShadows(mode),
    shadows: shadows(mode),
    shape: dsShape,
    typography,
  });
  theme.components = componentsOverrides(theme);
  return theme;
}

function appQueryClient() {
  return new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    defaultOptions: { queries: { retry: false } },
  });
}

function renderPricing(theme = appTheme()) {
  return render(
    <QueryClientProvider client={appQueryClient()}>
      <PricingPage />
    </QueryClientProvider>,
    { theme },
  );
}

const cssSize = (value) => (typeof value === "number" ? `${value}px` : value);

function ClosedUpgradeDialogPlans() {
  const { isLoading } = usePlansAndAddons(false);
  return <div aria-busy={isLoading} />;
}

describe("Plans — theme, query & contract checks", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockGet.mockResolvedValue(plans());
  });

  it("reports a failed plans read once, on the page, with no toast", async () => {
    mockGet.mockRejectedValue(UNAVAILABLE);
    renderPricing();

    expect(
      await screen.findByText("Plans couldn't be loaded"),
    ).toBeInTheDocument();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("adds no toast to a failed plans read while the closed upgrade dialog also reads plans", async () => {
    mockGet.mockImplementation(
      () =>
        new Promise((_resolve, reject) => {
          setTimeout(() => reject(UNAVAILABLE), 50);
        }),
    );
    render(
      <QueryClientProvider client={appQueryClient()}>
        <PricingPage />
        <ClosedUpgradeDialogPlans />
      </QueryClientProvider>,
      { theme: appTheme() },
    );

    expect(
      await screen.findByText("Plans couldn't be loaded"),
    ).toBeInTheDocument();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("keeps the toast for a plans read that shows no failure of its own", async () => {
    mockGet.mockRejectedValue(UNAVAILABLE);
    const client = appQueryClient();
    const wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(() => usePlansAndAddons(), { wrapper });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(expect.any(String), {
      variant: "error",
    });
  });

  it("shows the Plans title above the loading skeleton", () => {
    mockGet.mockReturnValue(new Promise(() => {}));
    const { container } = renderPricing();

    expect(container.querySelector(".MuiSkeleton-root")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Plans" })).toBeInTheDocument();
    expect(screen.queryByTestId("unified-plan-ladder")).toBeNull();
  });

  it("shows the Plans title above Plans couldn't be loaded", async () => {
    mockGet.mockRejectedValue(UNAVAILABLE);
    renderPricing();

    expect(
      await screen.findByText("Plans couldn't be loaded"),
    ).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Plans" })).toBeInTheDocument();
  });

  it.each([
    ["developer", ["Upgrade to Team"]],
    ["team", []],
  ])(
    "keeps at most one filled button inside the plan ladder in the %s view",
    async (currentPlan, filled) => {
      mockGet.mockResolvedValue(plans({ currentPlan }));
      renderPricing();
      const ladder = await screen.findByTestId("unified-plan-ladder");

      const contained = Array.from(
        ladder.querySelectorAll(".MuiButton-contained"),
        (button) => button.textContent,
      );
      expect(contained).toEqual(filled);
    },
  );

  it("sets the comparison and metered table headers in the theme's header type", async () => {
    const theme = appTheme();
    const { head } = theme.components.MuiTableCell.styleOverrides;
    renderPricing(theme);

    const expectHeaderType = (scope, names) =>
      names.forEach((name) => {
        const header = within(scope).getByRole("columnheader", { name });
        expect(getComputedStyle(header).fontSize).toBe(cssSize(head.fontSize));
        expect(getComputedStyle(header).fontWeight).toBe(
          String(head.fontWeight),
        );
      });

    const accordion = await screen.findByTestId("compare-plans-accordion");
    fireEvent.click(
      within(accordion).getByRole("button", { name: /Compare plans/i }),
    );
    expectHeaderType(accordion, [
      "Feature",
      "Developer",
      "Team",
      "Business",
      "Enterprise",
    ]);

    fireEvent.click(screen.getByRole("button", { name: /All usage rates/i }));
    const metered = await screen.findByTestId("metered-allowances");
    expectHeaderType(metered, ["Meter", "Usage range", "Price per unit"]);
  });

  it("puts the unit right after each formatted price in the metered allowances", async () => {
    renderPricing();
    await screen.findByTestId("unified-plan-ladder");
    fireEvent.click(screen.getByRole("button", { name: /All usage rates/i }));
    const metered = await screen.findByTestId("metered-allowances");

    const units = within(metered).getAllByText("per GB");
    const prices = units.map(
      (unit) => unit.previousElementSibling?.textContent,
    );
    expect(prices).toEqual(["$2.00", "$1.50"]);
    units.forEach((unit) => {
      expect(getComputedStyle(unit.parentElement).justifyContent).not.toBe(
        "space-between",
      );
    });
  });
});

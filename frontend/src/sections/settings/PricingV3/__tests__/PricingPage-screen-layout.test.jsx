import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { shadows } from "src/theme/shadows";
import { customShadows } from "src/theme/custom-shadows";
import { dsShape } from "src/theme/ds-tokens";
import { componentsOverrides } from "src/theme/overrides";

import PricingPage from "../PricingPage";

// Screen-pass layout checks for Settings > Plans & pricing, under the app theme.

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

const PLANS = {
  data: {
    result: {
      current_plan: "team",
      billing_interval: "monthly",
      security_pack_enabled: false,
      pricing: {},
    },
  },
};

const SIDES = ["Top", "Right", "Bottom", "Left"];

function appTheme(mode) {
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

function renderPricing(mode = "light") {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <PricingPage />
    </QueryClientProvider>,
    { theme: appTheme(mode) },
  );
}

function paddings(element) {
  const style = getComputedStyle(element);
  return SIDES.map((side) => style[`padding${side}`]);
}

async function loadedPagePadding() {
  mockGet.mockResolvedValue(PLANS);
  const loaded = renderPricing();
  expect(await screen.findByTestId("unified-plan-ladder")).toBeInTheDocument();
  const padding = paddings(loaded.container.firstChild);
  loaded.unmount();
  return padding;
}

describe("Plans & pricing screen layout", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockGet.mockResolvedValue(PLANS);
  });

  it("keeps the Plans loading skeleton on the loaded page's edges", async () => {
    const loadedPadding = await loadedPagePadding();

    mockGet.mockReturnValue(new Promise(() => {}));
    const { container } = renderPricing();
    expect(container.querySelector(".MuiSkeleton-root")).toBeInTheDocument();
    expect(screen.queryByTestId("unified-plan-ladder")).toBeNull();
    expect(paddings(container.firstChild)).toEqual(loadedPadding);
  });

  it("keeps Plans couldn't be loaded on the loaded page's edges", async () => {
    const loadedPadding = await loadedPagePadding();

    mockGet.mockRejectedValue(new Error("Not found"));
    const { container } = renderPricing();
    expect(
      await screen.findByText("Plans couldn't be loaded"),
    ).toBeInTheDocument();
    expect(paddings(container.firstChild)).toEqual(loadedPadding);
  });

  it.each(["light", "dark"])(
    "makes all 4 plan cards equal-height flex columns so CTAs share a baseline (%s)",
    async (mode) => {
      renderPricing(mode);
      expect(
        await screen.findByTestId("unified-plan-ladder"),
      ).toBeInTheDocument();

      ["developer", "team", "business", "enterprise"].forEach((key) => {
        const card = screen.getByTestId(`unified-plan-card-${key}`);
        const body = card.lastElementChild;

        expect(body.querySelector("ul")).not.toBeNull();
        expect(getComputedStyle(card).display).toBe("flex");
        expect(getComputedStyle(card).flexDirection).toBe("column");

        const bodyStyle = getComputedStyle(body);
        expect(bodyStyle.display).toBe("flex");
        expect(bodyStyle.flexDirection).toBe("column");
        expect(bodyStyle.flexGrow).toBe("1");
      });
    },
  );
});

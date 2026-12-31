import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import LiveSettings from "../LiveSettings";
import {
  capToUsdInput,
  creditsAsUnitUsd,
  creditsAsUsd,
  creditsAsUsdWords,
  estimateAsUsd,
  isUsdInput,
  usdInputToCap,
} from "../creditUnit";

const state = vi.hoisted(() => ({
  get: vi.fn(),
  put: vi.fn(),
  post: vi.fn(),
  pricing: null,
}));
vi.mock("src/utils/axios", () => ({
  default: { get: state.get, put: state.put, post: state.post },
  readQuery: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

const theme = createTheme({ palette: palette("light"), typography });
const ok = (result) => Promise.resolve({ data: { status: true, result } });
const LIMIT = "Monthly credit limit (USD)";
const show = async (config = {}) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter>
          <LiveSettings
            projectId="one"
            config={{
              project_id: "one",
              status: "live",
              reading_mode: "basic",
              coverage_rate: 1,
              readiness_s: 600,
              ...config,
            }}
            onClose={vi.fn()}
          />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
  await waitFor(() => expect(state.get).toHaveBeenCalled());
};
const save = async () => {
  fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
  await waitFor(() => expect(state.put).toHaveBeenCalledTimes(1));
  return state.put.mock.calls[0][1];
};

beforeEach(() => {
  state.pricing = {
    billed: true,
    per_1k: { topics: { fast: 1474 } },
    cap: { used: 1251.2 },
  };
  state.get.mockReset().mockImplementation(() => ok(state.pricing));
  state.put
    .mockReset()
    .mockImplementation((_url, body) => ok({ reading_mode: "basic", ...body }));
  state.post.mockReset().mockImplementation(() => ok({}));
});

describe("The unit of Topics' costs", () => {
  it.each([
    [1474, "$14.74"],
    [100, "$1.00"],
    [123_456_700, "$1,234,567.00"],
    [0, "$0.00"],
    [-1, "$0.00"],
    [-0.01, "$0.00"],
    // Something was spent, so it never reads as nothing.
    [0.4, "<$0.01"],
    [0.9999999, "<$0.01"],
    [1.4999999, "$0.01"],
    [1.4999999999999998, "$0.01"],
    [1.5, "$0.02"],
    [255.5, "$2.56"],
    [2 ** 52 + 1, "$45,035,996,273,704.97"],
    [null, "–"],
    [undefined, "–"],
  ])("says %s credits of the server's as %s", (credits, words) => {
    expect(creditsAsUsd(credits)).toBe(words);
  });

  it.each([
    [0.1, "$0.001"],
    [0.06, "$0.0006"],
    [0.5, "$0.005"],
    [1, "$0.01"],
    [150, "$1.50"],
    [0, "$0.00"],
    [null, "–"],
  ])("formats %s per-unit server credits as %s", (credits, words) => {
    expect(creditsAsUnitUsd(credits)).toBe(words);
  });

  it.each([
    [0.4, "under $0.01"],
    [60, "about $0.60"],
    [1474, "about $14.74"],
    [0, "about $0.00"],
  ])("phrases %s credits in prose as %s", (credits, words) => {
    expect(creditsAsUsdWords(credits)).toBe(words);
  });

  it("rounds estimateAsUsd up to a started cent without float drift", () => {
    expect(estimateAsUsd(0.07 * 100)).toBe("~$0.07");
    expect(estimateAsUsd(12.1)).toBe("~$0.13");
    expect(estimateAsUsd(0.1)).toBe("~$0.01");
    expect(estimateAsUsd(-1)).toBe("~$0.00");
    expect(estimateAsUsd(undefined)).toBe("–");
  });

  it.each([
    [2500, "25"],
    [1474, "14.74"],
    [0, "0"],
    [12.5, "0.125"],
    [null, ""],
  ])("takes the limit %s to the field as %s, and back", (cap, text) => {
    expect(capToUsdInput(cap)).toBe(text);
    expect(usdInputToCap(text)).toBe(cap);
    expect(isUsdInput(text)).toBe(true);
  });

  // 1e308 is a number in dollars and none any more in the server's unit.
  it.each([
    "1e309",
    "Infinity",
    "-Infinity",
    "1e308",
    "NaN",
    "abc",
    "-1",
    " ",
    " 5",
    "0x10",
  ])("takes %s for no limit that can be saved", (text) => {
    expect(isUsdInput(text)).toBe(false);
    expect(() => usdInputToCap(text)).toThrow("not a valid amount");
  });
});

describe("LiveSettings", () => {
  it("shows the price and what was used in dollars, and no bare credits", async () => {
    await show();
    expect(await screen.findByText("Used this month · $12.51")).toBeVisible();
    fireEvent.click(screen.getByRole("radio", { name: "AI-assisted" }));
    expect(screen.getByText("Est. $14.74 / 1,000 sessions")).toBeVisible();
    expect(screen.getByRole("dialog")).not.toHaveTextContent(/[\d,.]+ credits/);
  });

  it("shows the saved limit in dollars, and saves the one that is typed in the server's unit", async () => {
    await show({ credits: { cap: 2500 } });
    const limit = await screen.findByLabelText(LIMIT);
    expect(limit).toHaveValue(25);
    fireEvent.change(limit, { target: { value: "14.74" } });
    expect(await save()).toMatchObject({ credit_cap: 1474 });
  });

  it("takes the limit away where the field is emptied", async () => {
    await show({ credits: { cap: 2500 } });
    fireEvent.change(await screen.findByLabelText(LIMIT), {
      target: { value: "" },
    });
    expect(await save()).toMatchObject({ credit_cap: null });
  });

  it("saves no limit that is too large to be sent", async () => {
    await show({ credits: { cap: 2500 } });
    const limit = await screen.findByLabelText(LIMIT);
    fireEvent.change(limit, { target: { value: "1e308" } });
    expect(limit).toHaveAttribute("aria-invalid", "true");
    expect(
      screen.getByRole("button", { name: "Save settings" }),
    ).toBeDisabled();
  });

  it("does not take the limit away for text the field can't read", async () => {
    await show({ credits: { cap: 2500 } });
    const limit = await screen.findByLabelText(LIMIT);
    // What a browser makes of a typed 1e309.
    Object.defineProperty(limit, "validity", { value: { badInput: true } });
    fireEvent.input(limit, { target: { value: "" } });
    expect(limit).toHaveAttribute("aria-invalid", "true");
    expect(
      screen.getByRole("button", { name: "Save settings" }),
    ).toBeDisabled();
    expect(state.put).not.toHaveBeenCalled();
  });

  it("writes no limit that nobody changed", async () => {
    await show({ credits: { cap: 2500 } });
    await screen.findByLabelText(LIMIT);
    expect(await save()).not.toHaveProperty("credit_cap");
  });

  it("asks for no limit where nothing is billed", async () => {
    state.pricing = { billed: false, per_1k: { topics: {} }, cap: {} };
    await show();
    expect(screen.queryByLabelText(LIMIT)).toBeNull();
    expect(await save()).not.toHaveProperty("credit_cap");
  });

  it.each([
    [undefined, null],
    [2500, 2500],
  ])(
    "says the limit %s when Basic becomes AI, though nobody changed it",
    async (cap, sent) => {
      await show({ credits: { cap } });
      await screen.findByLabelText(LIMIT);
      fireEvent.click(screen.getByRole("radio", { name: "AI-assisted" }));
      fireEvent.click(
        screen.getByRole("checkbox", {
          name: "I understand that model calls use AI credits.",
        }),
      );
      const body = await save();
      expect(body).toMatchObject({ reading_mode: "model" });
      expect(body).toHaveProperty("credit_cap", sent);
    },
  );
});

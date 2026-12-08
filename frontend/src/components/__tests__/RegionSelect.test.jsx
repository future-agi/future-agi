import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import axios from "src/utils/axios";
import { AWS_LINK_CODE_STORAGE_KEY } from "src/auth/aws-marketplace-link";
import RegionSelect from "../RegionSelect";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: { auth: { config: "/accounts/config/" } },
}));

// Public /accounts/config/ response captured from hosted US on 28 Nov.
const hostedUS = {
  status: true,
  result: {
    cloud: true,
    region: "us",
    available_regions: [
      { code: "us", label: "US (Ohio)", app_url: "https://app.futureagi.com" },
      { code: "eu", label: "EU (Frankfurt)", app_url: "https://eu.futureagi.com" },
    ],
  },
};

async function renderAfterRequest() {
  // Flush the config request before checking absence: the initial render is
  // empty for every response, including a successful multi-region response.
  await act(async () => {
    render(<RegionSelect />);
  });
  expect(axios.get).toHaveBeenCalledWith("/accounts/config/");
}

afterEach(() => {
  axios.get.mockReset();
  vi.unstubAllGlobals();
  sessionStorage.clear();
});

const REGION_NOTE = /launch the software again from AWS Marketplace/;

describe("RegionSelect", () => {
  it.each(["/auth/jwt/login", "/auth/jwt/register"])(
    "offers both hosted regions and preserves the full %s URL when switching",
    async (path) => {
      const suffix = `${path}?returnTo=%2Fdashboard#continue`;
      // jsdom does not implement cross-origin navigation. Capture href writes
      // without replacing the real menu or its change handler.
      vi.stubGlobal("location", new URL(`https://app.futureagi.com${suffix}`));
      axios.get.mockResolvedValue({ data: hostedUS });
      await renderAfterRequest();

      const select = screen.getByRole("combobox");
      expect(select).toHaveTextContent("US (Ohio)");
      fireEvent.mouseDown(select);
      const menu = within(screen.getByRole("listbox"));
      expect(menu.getByRole("option", { name: "US (Ohio)" })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      fireEvent.click(menu.getByRole("option", { name: "EU (Frankfurt)" }));
      expect(window.location.href).toBe(`https://eu.futureagi.com${suffix}`);
    },
  );

  it.each([
    ["cloud is false", { cloud: false }],
    ["only one region is available", { available_regions: [hostedUS.result.available_regions[0]] }],
  ])("is hidden when %s", async (_description, overrides) => {
    axios.get.mockResolvedValue({
      data: { ...hostedUS, result: { ...hostedUS.result, ...overrides } },
    });
    await renderAfterRequest();
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
  });

  it("is hidden when the config request fails", async () => {
    axios.get.mockRejectedValue(new Error("Config unavailable"));
    await renderAfterRequest();
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
  });

  it("warns about a pending AWS Marketplace link", async () => {
    sessionStorage.setItem(AWS_LINK_CODE_STORAGE_KEY, "synthetic-code");
    axios.get.mockResolvedValue({ data: hostedUS });
    await renderAfterRequest();
    expect(screen.getByRole("combobox")).toBeInTheDocument();
    expect(screen.getByText(REGION_NOTE)).toBeInTheDocument();
  });

  it("shows no link note without a pending link", async () => {
    axios.get.mockResolvedValue({ data: hostedUS });
    await renderAfterRequest();
    expect(screen.getByRole("combobox")).toBeInTheDocument();
    expect(screen.queryByText(REGION_NOTE)).not.toBeInTheDocument();
  });
});

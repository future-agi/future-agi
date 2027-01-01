import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import EvalsListView from "../EvalsListView";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("react-router", async (original) => ({
  ...(await original()),
  useNavigate: () => vi.fn(),
}));
vi.mock("src/components/filter", () => ({
  ObjectFilterPanel: () => null,
}));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: vi.fn(() => Promise.resolve({ data: { result: {} } })) },
}));
vi.mock("../../hooks/useEvalsList", () => ({
  useEvalsList: () => ({ data: { items: [], total: 0 }, isLoading: false }),
  useBulkDeleteEvals: () => ({ mutateAsync: vi.fn() }),
  useEvalsListCharts: () => ({ data: null, isLoading: false }),
}));
vi.mock("src/sections/project/VolumeBarChart", () => ({
  default: () => null,
}));
vi.mock("../ErrorRateSparkline", () => ({ default: () => null }));

describe("EvalsListView tag filter chips", () => {
  it("renders the selected tag as a neutral chip, not a filled primary one", async () => {
    render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <EvalsListView />
      </QueryClientProvider>,
    );

    const label = "Security & Red Teaming";
    const chip = screen.getByText(label).closest(".MuiChip-root");
    expect(chip).toHaveAttribute("aria-pressed", "false");
    expect(chip.className).toContain("MuiChip-outlined");

    await userEvent.click(chip);

    const selected = screen.getByText(label).closest(".MuiChip-root");
    expect(selected).toHaveAttribute("aria-pressed", "true");
    expect(selected.className).not.toMatch(
      /MuiChip-colorPrimary|MuiChip-filledPrimary/,
    );
    expect(selected.className).toContain("MuiChip-colorDefault");
    expect(screen.getByText("Clear")).toBeInTheDocument();
  });
});

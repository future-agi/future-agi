import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { EVAL_TAGS, TAG_LOOKUP } from "../../constant";
import {
  DEFAULT_VISIBLE_TIER_COUNT,
  EVAL_CATALOG_TIERS,
  isTierFilterActive,
  toggleTierFilterTags,
} from "../../evalCatalogTiers";
import EvalsListView from "../EvalsListView";

const h = vi.hoisted(() => ({
  useEvalsListSpy: vi.fn(),
}));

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
  default: {
    get: vi.fn(() => Promise.resolve({ data: { result: {} } })),
    post: vi.fn(() => Promise.resolve({ data: { result: [] } })),
  },
}));

vi.mock("../../hooks/useEvalsList", () => ({
  useEvalsList: (params) => {
    h.useEvalsListSpy(params);
    return { data: { items: [], total: 0 }, isLoading: false };
  },
  useBulkDeleteEvals: () => ({ mutateAsync: vi.fn() }),
  useEvalsListCharts: () => ({ data: null, isLoading: false }),
}));

vi.mock("src/sections/project/VolumeBarChart", () => ({
  default: () => null,
}));

vi.mock("../ErrorRateSparkline", () => ({ default: () => null }));

const renderList = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <EvalsListView />
    </QueryClientProvider>,
  );

beforeEach(() => {
  vi.clearAllMocks();
});

describe("evalCatalogTiers helpers & catalog tags", () => {
  it("defines all 21 unique tiers with non-empty canonical tags", () => {
    expect(EVAL_CATALOG_TIERS).toHaveLength(21);
    const ids = new Set(EVAL_CATALOG_TIERS.map((t) => t.id));
    expect(ids.size).toBe(21);
    EVAL_CATALOG_TIERS.forEach((tier, idx) => {
      expect(tier.tier).toBe(idx + 1);
      expect(tier.tags.length).toBeGreaterThan(0);
      tier.tags.forEach((tagValue) => {
        expect(TAG_LOOKUP[tagValue]).toBeDefined();
      });
    });
  });

  it("exposes new catalog tags (Voice, CUA, Simulation, Security, Privacy, Reasoning, Multimodal, Adversarial)", () => {
    const tagValues = EVAL_TAGS.map((t) => t.value);
    expect(tagValues).toEqual(
      expect.arrayContaining([
        "VOICE",
        "CUA",
        "SIMULATION",
        "SECURITY",
        "PRIVACY",
        "REASONING",
        "MULTIMODAL",
        "ADVERSARIAL",
      ]),
    );
    expect(TAG_LOOKUP.voice?.value).toBe("VOICE");
    expect(TAG_LOOKUP.computer_use?.value).toBe("CUA");
    expect(TAG_LOOKUP.simulation?.value).toBe("SIMULATION");
  });

  it("toggles tier tags idempotently and matches case-insensitively", () => {
    const tier15 = EVAL_CATALOG_TIERS.find((t) => t.id === "tier-15");
    expect(isTierFilterActive([], tier15)).toBe(false);

    const added = toggleTierFilterTags([], tier15);
    expect(added).toEqual(["VOICE", "AUDIO"]);
    expect(isTierFilterActive(["voice", "audio"], tier15)).toBe(true);

    const removed = toggleTierFilterTags(added, tier15);
    expect(removed).toEqual([]);
    expect(isTierFilterActive(removed, tier15)).toBe(false);
  });
});

describe("EvalsListView catalog tier filter chips", () => {
  it("renders default visible tiers, expands to all 21 tiers, and forwards selected tier tags to useEvalsList", async () => {
    const user = userEvent.setup();
    renderList();

    const group = screen.getByRole("group", {
      name: "Evaluation catalog tier filters",
    });
    const initialTierChips = group.querySelectorAll("[data-tier-id]");
    expect(initialTierChips).toHaveLength(DEFAULT_VISIBLE_TIER_COUNT);

    await user.click(within(group).getByText("All 21 tiers"));
    expect(group.querySelectorAll("[data-tier-id]")).toHaveLength(21);

    const tier16 = within(group)
      .getByText("T16 · CUA")
      .closest(".MuiChip-root");
    expect(tier16).toHaveAttribute("aria-pressed", "false");
    expect(tier16.className).toContain("MuiChip-outlined");

    await user.click(tier16);

    const selectedTier16 = within(group)
      .getByText("T16 · CUA")
      .closest(".MuiChip-root");
    expect(selectedTier16).toHaveAttribute("aria-pressed", "true");
    expect(selectedTier16.className).toContain("MuiChip-colorDefault");
    expect(selectedTier16.className).not.toMatch(
      /MuiChip-colorPrimary|MuiChip-filledPrimary/,
    );

    const lastCall = h.useEvalsListSpy.mock.calls.at(-1)?.[0];
    expect(lastCall?.page).toBe(0);
    expect(lastCall?.filters).toEqual({ tags: ["CUA"] });

    // Deselecting clears the tags filter cleanly
    await user.click(selectedTier16);
    const afterClearCall = h.useEvalsListSpy.mock.calls.at(-1)?.[0];
    expect(afterClearCall?.filters).toBeNull();
  });
});

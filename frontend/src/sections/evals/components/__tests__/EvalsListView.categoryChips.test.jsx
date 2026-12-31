import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { EVAL_TAGS, TAG_LOOKUP } from "../../constant";
import { matchesTagFilter, tagLabels, toggleCategory } from "../tagUtils";
import EvalsListView from "../EvalsListView";

const h = vi.hoisted(() => ({ list: vi.fn(), data: null }));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("react-router", async (original) => ({
  ...(await original()),
  useNavigate: () => vi.fn(),
}));
vi.mock("src/components/filter", () => ({ ObjectFilterPanel: () => null }));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: {
    get: vi.fn(() => Promise.resolve({ data: { result: {} } })),
    post: vi.fn(() => Promise.resolve({ data: { result: [] } })),
  },
}));
vi.mock("../../hooks/useEvalsList", () => ({
  useEvalsList: (params) => {
    h.list(params);
    return { data: h.data, isLoading: !h.data };
  },
  useBulkDeleteEvals: () => ({ mutateAsync: vi.fn() }),
  useEvalsListCharts: () => ({ data: null, isLoading: false }),
}));
vi.mock("src/sections/project/VolumeBarChart", () => ({
  default: () => null,
}));
vi.mock("../ErrorRateSparkline", () => ({ default: () => null }));

const tree = () => (
  <QueryClientProvider
    client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
  >
    <EvalsListView />
  </QueryClientProvider>
);

const NONE = Object.fromEntries(EVAL_TAGS.map((tag) => [tag.value, 0]));
const answer = (counts) => ({
  items: [],
  total: 0,
  ...(counts ? { category_counts: { ...NONE, ...counts } } : {}),
});
const chips = () =>
  [...document.querySelectorAll("[data-category]")].map((chip) => [
    chip.dataset.category,
    chip.textContent,
    chip.getAttribute("aria-pressed"),
  ]);
const lastFilters = () => h.list.mock.calls.at(-1)[0].filters;

beforeEach(() => {
  vi.clearAllMocks();
  h.data = answer();
});

describe("evaluation categories", () => {
  it("are 17, and no stored tag is in two of them", () => {
    expect(EVAL_TAGS).toHaveLength(17);
    const all = EVAL_TAGS.flatMap((tag) => tag.match);
    expect(new Set(all).size).toBe(all.length);
    EVAL_TAGS.forEach((tag) => {
      expect(tag.icon).toMatch(/^solar:/);
      expect(tag.label).toBeTruthy();
    });
  });

  it.each([
    ["RED_TEAMING", "SECURITY_RED_TEAMING"],
    ["red_teaming", "SECURITY_RED_TEAMING"],
    ["Red Teaming", "SECURITY_RED_TEAMING"],
    ["RETRIEVAL_SYSTEMS", "RAG_GROUNDING"],
    ["Hallucination", "RAG_GROUNDING"],
    ["chatbot_behaviors", "CONVERSATION"],
    ["voice", "VOICE_AUDIO"],
    ["Audio", "VOICE_AUDIO"],
    ["computer_use", "CUA"],
    ["Medical", "HEALTHCARE"],
    ["insurance", "FINANCE_INSURANCE"],
    ["PDF", "MULTIMODAL"],
    ["SAFETY_MODERATION", "SAFETY_MODERATION"],
  ])("find the stored tag %s in %s", (tag, category) => {
    expect(TAG_LOOKUP[tag]?.value).toBe(category);
  });

  it("name a row's category once and leave other tags as they are", () => {
    expect(tagLabels(["Voice", "Latency", "Call Metrics", "refunds"])).toEqual([
      "Voice & Audio",
      "refunds",
    ]);
  });

  it("toggle off every tag they cover", () => {
    const security = TAG_LOOKUP.SECURITY_RED_TEAMING;
    expect(toggleCategory(undefined, security)).toEqual([
      "SECURITY_RED_TEAMING",
    ]);
    expect(
      toggleCategory(["Red Teaming", "refunds", "security"], security),
    ).toEqual(["refunds"]);
  });

  it("match loaded rows as the server does", () => {
    const wanted = ["SECURITY_RED_TEAMING"];
    expect(matchesTagFilter(["Adversarial"], wanted)).toBe(true);
    expect(matchesTagFilter(["red_teaming"], wanted)).toBe(true);
    expect(matchesTagFilter(["Safety"], wanted)).toBe(false);
    expect(matchesTagFilter(undefined, wanted)).toBe(false);
    // An older tag is only itself.
    expect(matchesTagFilter(["Red Teaming"], ["RED_TEAMING"])).toBe(true);
    expect(matchesTagFilter(["Security"], ["RED_TEAMING"])).toBe(false);
  });
});

describe("EvalsListView category chips", () => {
  it("show no tier pills", () => {
    render(tree());
    expect(screen.queryByText("Tiers")).not.toBeInTheDocument();
    expect(screen.queryByText(/^T\d+ ·/)).not.toBeInTheDocument();
    expect(screen.queryByText(/tiers$/)).not.toBeInTheDocument();
  });

  it("show the count of each category and leave out the empty ones", () => {
    h.data = answer({ RAG_GROUNDING: 18, CUA: 8 });
    render(tree());
    expect(chips()).toEqual([
      ["RAG_GROUNDING", "RAG & Grounding · 18", "false"],
      ["CUA", "Computer Use (CUA) · 8", "false"],
    ]);
  });

  it("all show without a count when the server sends none", () => {
    render(tree());
    expect(chips().map(([, text]) => text)).toEqual(
      EVAL_TAGS.map((tag) => tag.label),
    );
  });

  it("keep the last counts while the next list loads", () => {
    h.data = answer({ CUA: 8 });
    const { rerender } = render(tree());
    h.data = undefined;
    rerender(tree());
    expect(chips()).toEqual([["CUA", "Computer Use (CUA) · 8", "false"]]);
  });

  it("send the category alone, and toggle it off", async () => {
    h.data = answer({ SECURITY_RED_TEAMING: 16, SALES: 5 });
    render(tree());

    await userEvent.click(screen.getByText("Security & Red Teaming · 16"));
    expect(lastFilters()).toEqual({ tags: ["SECURITY_RED_TEAMING"] });
    expect(h.list.mock.calls.at(-1)[0].page).toBe(0);

    await userEvent.click(screen.getByText("Sales · 5"));
    expect(lastFilters()).toEqual({ tags: ["SECURITY_RED_TEAMING", "SALES"] });

    await userEvent.click(screen.getByText("Security & Red Teaming · 16"));
    expect(lastFilters()).toEqual({ tags: ["SALES"] });

    await userEvent.click(screen.getByText("Sales · 5"));
    expect(lastFilters()).toBeNull();
    expect(screen.queryByText("Clear")).not.toBeInTheDocument();
  });

  it("clear every picked category at once", async () => {
    h.data = answer({ CODE: 18, SALES: 5 });
    render(tree());
    await userEvent.click(screen.getByText("Code · 18"));
    await userEvent.click(screen.getByText("Sales · 5"));

    const clear = screen.getByText("Clear").closest(".MuiChip-root");
    await userEvent.click(clear.querySelector(".MuiChip-deleteIcon"));

    expect(lastFilters()).toBeNull();
    expect(chips().map(([, , pressed]) => pressed)).toEqual(["false", "false"]);
  });

  it("keep a picked category that is now empty until it is unpicked", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const view = () => (
      <QueryClientProvider client={client}>
        <EvalsListView />
      </QueryClientProvider>
    );
    h.data = answer({ SALES: 5, CODE: 18 });
    const { rerender } = render(view());

    await userEvent.click(screen.getByText("Sales · 5"));
    h.data = answer({ CODE: 2 });
    rerender(view());
    expect(chips()).toEqual([
      ["CODE", "Code · 2", "false"],
      ["SALES", "Sales · 0", "true"],
    ]);

    await userEvent.click(screen.getByText("Sales · 0"));
    expect(chips()).toEqual([["CODE", "Code · 2", "false"]]);
  });
});

import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import { rulesOf } from "src/utils/__tests__/styleRules";
import EvaluationTypes from "../EvaluationType/EvaluationTypes";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {
    develop: {
      eval: { getEvalsList: (datasetId) => `/datasets/${datasetId}/evals` },
    },
  },
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid="icon">{icon}</span>,
}));

// What a phone (below sm) gets; jsdom ignores @media, so the rules are read
// from the emitted style tags.
const XS_DOWN = "@media(max-width:599.95px)";
const SM_UP = "@media(min-width:600px)";

const evalList = {
  data: {
    result: {
      evals: [
        {
          id: "eval-1",
          name: "Quality score",
          description: "Checks quality",
          eval_template_tags: ["LLMS"],
        },
      ],
    },
  },
};

function renderPane(props = {}) {
  axios.get.mockResolvedValue(evalList);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = render(
    <QueryClientProvider client={queryClient}>
      <EvaluationTypes
        datasetId="dataset-1"
        onClose={() => {}}
        onOptionClick={() => {}}
        {...props}
      />
    </QueryClientProvider>,
  );
  return { ...view, pane: view.container.firstChild };
}

// A phone-width screen: the down-sm query matches.
function mockPhone() {
  window.matchMedia.mockImplementation((query) => ({
    matches: /max-width:\s*599\.95px/.test(query),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
}

const desktopMatchMedia = window.matchMedia.getMockImplementation();

afterEach(() => {
  cleanup();
  window.matchMedia.mockImplementation(desktopMatchMedia);
  vi.clearAllMocks();
});

describe("preset evaluations pane on a phone", () => {
  it("covers the whole drawer at full width on a phone", () => {
    const { pane } = renderPane();
    const xs = rulesOf(pane)[XS_DOWN];
    expect(xs).toBeDefined();
    expect(xs.position).toBe("absolute");
    expect(xs.inset).toMatch(/^0(px)?$/);
    expect(xs.width).toBe("100%");
    expect(xs.height).toBe("100%");
    expect(Number(xs["z-index"])).toBeGreaterThan(10);
    expect(xs["background-color"]).toBeTruthy();
  });

  it("covers the drawer on a phone in its narrow form too", () => {
    const { pane } = renderPane({ isNarrow: true });
    const xs = rulesOf(pane)[XS_DOWN];
    expect(xs?.position).toBe("absolute");
    expect(xs?.width).toBe("100%");
  });

  it("stacks the eval cards in one column on a phone", async () => {
    renderPane();
    const card = await screen.findByText("Quality score");
    const grid = [...document.querySelectorAll(".MuiBox-root")].find(
      (el) => rulesOf(el).base?.display === "grid" && el.contains(card),
    );
    const rules = rulesOf(grid);
    expect(rules.base["grid-template-columns"]).toBe("repeat(2, 1fr)");
    expect(rules[XS_DOWN]?.["grid-template-columns"]).toBe("1fr");
  });

  it("shows a back button to the evaluations list on a phone", async () => {
    mockPhone();
    const onClose = vi.fn();
    renderPane({ onClose });
    const back = await screen.findByRole("button", {
      name: "Back to evaluations",
    });
    expect(back).toHaveTextContent("Back");
    expect(screen.queryByRole("button", { name: "Close" })).toBeNull();
    fireEvent.click(back);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("keeps its 60vw side pane from sm up", () => {
    const { pane } = renderPane();
    const rules = rulesOf(pane);
    expect(rules.base.width).toBe("60vw");
    expect(rules.base.height).toBe("100vh");
    expect(rules.base["border-right"]).toBe("1px solid");
    expect(rules.base.position).toBeUndefined();
    expect(rules[SM_UP]).toBeUndefined();
  });

  it("keeps its 51vw narrow side pane from sm up", () => {
    const { pane } = renderPane({ isNarrow: true });
    const rules = rulesOf(pane);
    expect(rules.base.width).toBe("51vw");
    expect(rules.base.height).toBe("100vh");
    expect(rules.base.position).toBeUndefined();
  });

  it("still reads Close on desktop and closes the pane", () => {
    const onClose = vi.fn();
    renderPane({ onClose });
    const close = screen.getByRole("button", { name: "Close" });
    expect(close).toHaveTextContent(/^Close$/);
    expect(screen.queryByRole("button", { name: /Back/ })).toBeNull();
    fireEvent.click(close);
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});

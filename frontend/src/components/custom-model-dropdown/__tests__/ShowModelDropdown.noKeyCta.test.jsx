// New experiment drawer, model list: with no provider key the list leads with
// one call to action above a short collapsed list; on a phone it is a bottom
// sheet with a title, Close and a scrim.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: { develop: { modelList: "/model-hub/api/models_list/" } },
}));
vi.mock("react-lazy-load-image-component", () => ({
  // eslint-disable-next-line react/prop-types
  LazyLoadImage: ({ alt, src, className, style, onError }) => (
    <img
      alt={alt}
      src={src}
      className={className}
      style={style}
      onError={onError}
    />
  ),
}));
vi.mock("src/components/custom-model-dropdown/EachCustomVoiceModel", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/RunPrompt/common", () => ({
  MODEL_TYPES: { LLM: "llm", STT: "stt", TTS: "tts", IMAGE: "image" },
}));

import ShowModelDropdown from "../ShowModelDropdown";
import { normalizeModelOption } from "../common";
import { byokRow, legacyRow, managedRow } from "./modelListContractFixtures";

function renderMenu(rows, props = {}, { inDrawer = false } = {}) {
  const anchor = document.createElement("div");
  if (inDrawer) {
    const drawer = document.createElement("div");
    drawer.setAttribute("data-testid", "experiment-drawer");
    drawer.appendChild(anchor);
    document.body.appendChild(drawer);
  } else {
    document.body.appendChild(anchor);
  }
  const onConfigOpen = vi.fn();
  const onClose = vi.fn();
  render(
    <ShowModelDropdown
      ref={{ current: anchor }}
      open
      searchDropdown
      hideCreateLabel
      options={rows.map(normalizeModelOption)}
      value=""
      isLoadingModelList={false}
      isFetchingNextPage={false}
      fetchNextPage={vi.fn()}
      setIsFocus={vi.fn()}
      setSearchQuery={vi.fn()}
      inputRef={{ current: null }}
      onChange={vi.fn()}
      onConfigOpen={onConfigOpen}
      onClose={onClose}
      {...props}
    />,
  );
  return { onConfigOpen, onClose };
}

const openaiRows = () => [
  legacyRow({ model_name: "gpt-4o", providers: "openai" }),
  legacyRow({ model_name: "gpt-4o-mini", providers: "openai" }),
  legacyRow({ model_name: "o3", providers: "openai" }),
];

const manyOpenai = () =>
  ["gpt-4o", "gpt-4o-mini", "o3", "o4-mini", "gpt-4.1"].map((m) =>
    legacyRow({ model_name: m, providers: "openai" }),
  );

const setPhone = (phone) => {
  window.matchMedia = (query) => ({
    matches: phone && /max-width/.test(query),
    media: query,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  });
};

describe("model menu: no provider key", () => {
  beforeEach(() => setPhone(false));

  it("leads with one call to action that opens the key flow", () => {
    const onAddKey = vi.fn();
    const h = renderMenu(manyOpenai(), { onAddKey });
    const cta = screen.getByTestId("no-key-cta");
    expect(cta).toHaveTextContent("Add an OpenAI key to run models");
    fireEvent.click(
      within(cta).getByRole("button", { name: "Add OpenAI key" }),
    );
    expect(h.onConfigOpen).toHaveBeenCalledTimes(1);
    expect(h.onConfigOpen.mock.calls[0][0].providers).toBe("openai");
    const list = screen.getByRole("group", { name: "Needs an OpenAI key" });
    expect(
      cta.compareDocumentPosition(list) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("keeps the older notice when the caller has no key form", () => {
    // Without a key form the older notice and group buttons stay as they were.
    renderMenu(manyOpenai());
    expect(screen.queryByTestId("no-key-cta")).toBeNull();
    expect(screen.getByTestId("no-usable-model-notice")).toBeInTheDocument();
  });

  it("keeps the list short until Show all is pressed", () => {
    renderMenu(manyOpenai(), { onAddKey: vi.fn() });
    expect(screen.getAllByTestId("model-row-lock")).toHaveLength(3);
    fireEvent.click(screen.getByRole("button", { name: "Show all 5 models" }));
    expect(screen.getAllByTestId("model-row-lock")).toHaveLength(5);
    expect(screen.queryByRole("button", { name: /Show all/ })).toBeNull();
  });

  it("shows no call to action and no Show all once a model can run", () => {
    renderMenu([...manyOpenai(), managedRow()], { onAddKey: vi.fn() });
    expect(screen.queryByTestId("no-key-cta")).toBeNull();
    expect(screen.queryByRole("button", { name: /Show all/ })).toBeNull();
    expect(screen.getAllByTestId("model-row-lock")).toHaveLength(5);
  });
});

describe("model menu: one call to action when no key is set", () => {
  beforeEach(() => setPhone(false));

  it("drops the repeated sentence and the group Add key", () => {
    renderMenu(manyOpenai(), { onAddKey: vi.fn() });
    expect(screen.getAllByTestId("no-key-cta")).toHaveLength(1);
    expect(screen.queryByTestId("no-usable-model-notice")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Add key/ })).toBeNull();
    // The locked rows stay, under a group that is still named for readers.
    expect(
      screen.getByRole("group", { name: "Needs an OpenAI key" }),
    ).toBeInTheDocument();
    expect(screen.getAllByTestId("model-row-lock")).toHaveLength(3);
  });
});

describe("model menu: one key", () => {
  beforeEach(() => setPhone(false));
  const byokOpenai = (name) =>
    byokRow({ model_name: name, providers: "openai" });

  it("says Using your OpenAI key once, not on every row", () => {
    renderMenu([
      byokOpenai("gpt-5.5"),
      byokOpenai("gpt-5.4"),
      byokOpenai("o3"),
    ]);
    expect(screen.getAllByText("Using your OpenAI key")).toHaveLength(1);
    expect(screen.queryByText("Your provider key")).toBeNull();
    ["gpt-5.5", "gpt-5.4", "o3"].forEach((m) =>
      expect(screen.getByText(m)).toBeInTheDocument(),
    );
  });

  it("names the key once for a list that mixes providers", () => {
    renderMenu([
      byokOpenai("gpt-5.5"),
      byokRow({ model_name: "claude-x", providers: "anthropic" }),
    ]);
    expect(screen.getAllByText("Using your provider keys")).toHaveLength(1);
    expect(screen.queryByText("Your provider key")).toBeNull();
  });

  it("leaves room under the last row of a list that scrolls, so it is not faded out", () => {
    const scrollHeight = Object.getOwnPropertyDescriptor(
      HTMLElement.prototype,
      "scrollHeight",
    );
    Object.defineProperty(HTMLElement.prototype, "scrollHeight", {
      configurable: true,
      get: () => 600,
    });
    try {
      renderMenu([byokOpenai("gpt-5.5"), byokOpenai("gpt-4")]);
      const scroll = screen.getByTestId("model-list-scroll");
      expect(getComputedStyle(scroll).paddingBottom).toMatch(
        /^(28px|0\.875rem)$/,
      );
    } finally {
      if (scrollHeight)
        Object.defineProperty(
          HTMLElement.prototype,
          "scrollHeight",
          scrollHeight,
        );
      else delete HTMLElement.prototype.scrollHeight;
    }
  });
});

describe("model menu: no gap above Show all", () => {
  beforeEach(() => setPhone(false));

  it("does not reserve list height while the no-key list is short, and does once it is expanded", () => {
    renderMenu(manyOpenai(), { onAddKey: vi.fn() });
    const body = screen.getByTestId("model-list-body");
    expect(parseFloat(getComputedStyle(body).minHeight) || 0).toBe(0);
    fireEvent.click(screen.getByRole("button", { name: "Show all 5 models" }));
    expect(getComputedStyle(body).minHeight).not.toMatch(/^0(px)?$/);
  });
});

describe("model menu: a panel inside the drawer", () => {
  beforeEach(() => setPhone(false));

  it("opens inside the drawer with a title and Close, and leaves the page undimmed", () => {
    const h = renderMenu(openaiRows(), {}, { inDrawer: true });
    const drawer = screen.getByTestId("experiment-drawer");
    const body = screen.getByTestId("model-list-body");
    expect(drawer).toContainElement(body);
    const panel = body.closest(".MuiPopover-root");
    expect(within(panel).getByText("Choose a model")).toBeInTheDocument();
    expect(panel.querySelector(".MuiBackdrop-root")).toBeNull();
    expect(getComputedStyle(panel).position).toBe("absolute");
    fireEvent.click(within(panel).getByRole("button", { name: "Close" }));
    expect(h.onClose).toHaveBeenCalledTimes(1);
  });

  it("keeps the anchored popover when no drawer is around it", () => {
    renderMenu(openaiRows());
    const panel = screen
      .getByTestId("model-list-body")
      .closest(".MuiPopover-root");
    expect(getComputedStyle(panel).position).not.toBe("absolute");
  });

  it("holds no spare room under the last row of a short list", () => {
    renderMenu(manyOpenai(), { onAddKey: vi.fn() }, { inDrawer: true });
    const scroll = screen.getByTestId("model-list-scroll");
    expect(parseFloat(getComputedStyle(scroll).paddingBottom) || 0).toBe(0);
  });
});

describe("model menu: phone sheet", () => {
  afterEach(() => setPhone(false));

  it("opens as a bottom sheet with a title, Close and a scrim", () => {
    setPhone(true);
    const h = renderMenu(openaiRows());
    const sheet = screen.getByTestId("model-sheet");
    expect(within(sheet).getByText("Choose a model")).toBeInTheDocument();
    fireEvent.click(within(sheet).getByRole("button", { name: "Close" }));
    expect(h.onClose).toHaveBeenCalledTimes(1);
    expect(document.querySelector(".MuiBackdrop-root")).not.toBeNull();
    expect(document.querySelector(".MuiBackdrop-root").className).not.toContain(
      "MuiBackdrop-invisible",
    );
  });

  it("keeps the anchored popover on wide screens", () => {
    setPhone(false);
    renderMenu(openaiRows());
    expect(screen.queryByTestId("model-sheet")).toBeNull();
  });
});

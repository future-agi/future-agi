// The step 1 search box on a phone: a short placeholder that fits one line,
// the same one wide screens show.
import React from "react";
import { cleanup, render, screen } from "src/utils/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import SourceCards from "../SourceCards";

vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  isSurfaceShown: () => true,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../BundledIcon", () => ({ default: () => null }));
vi.mock("../SourceLogo", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock(
  "src/sections/common/Connect/ConnectionPill",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: () => null,
  }),
);
vi.mock("src/api/develop/prompt", async (importOriginal) => ({
  ...(await importOriginal()),
  usePromptExecutions: () => ({ data: { pages: [] }, isPending: false }),
}));
vi.mock("src/api/experiment/use-get-agents", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetListOfAgents: () => ({ data: { pages: [] }, isPending: false }),
}));
vi.mock("../graphModels-g2", async (importOriginal) => ({
  ...(await importOriginal()),
  useGraphModels: () => ({ data: {}, isLoading: false }),
  withGraphModels: (graphs) => graphs,
}));

const setViewport = (width) => {
  window.matchMedia = (query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    return {
      matches: max ? width <= Number(max[1]) : false,
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
    };
  };
};
afterEach(() => {
  cleanup();
  setViewport(1440);
});

const mount = () =>
  render(
    <SourceCards
      datasetKind="rows"
      query=""
      onQuery={vi.fn()}
      onPickCard={vi.fn()}
      onPickEntry={vi.fn()}
    />,
  );

describe("step 1 search placeholder", () => {
  const placeholderAt = (width) => {
    setViewport(width);
    mount();
    const text = screen
      .getByTestId("source-search")
      .getAttribute("placeholder");
    cleanup();
    return text;
  };

  it("is short enough for one line on a phone", () => {
    const text = placeholderAt(390);
    expect(text).toMatch(/^Search /);
    expect(text.length).toBeLessThanOrEqual(40);
  });

  it("says the same on wide screens as on a phone", () => {
    expect(placeholderAt(1440)).toBe(placeholderAt(390));
  });
});

// Key caps ("/" to search, 1-6 on the cards) are for keyboards; a phone
// shows none of them.
describe("step 1 key hints", () => {
  const keyCaps = () => Array.from(document.querySelectorAll("kbd"));

  it("shows no key caps at 390 px", () => {
    setViewport(390);
    mount();
    expect(keyCaps()).toHaveLength(0);
    const search = screen.getByTestId("source-search");
    expect(search.closest(".MuiInputBase-root").textContent).not.toContain("/");
  });

  it("keeps the / search key on wide screens", () => {
    setViewport(1440);
    mount();
    expect(keyCaps().map((cap) => cap.textContent)).toContain("/");
  });
});

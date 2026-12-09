// New experiment drawer, model list: at desktop widths it is a sheet over the
// dimmed drawer with a title, a visible Back and Close; a click on the dimmed
// drawer closes it. On a phone it stays a bottom sheet with a title and
// Close. At every width the picked model is marked, the search box says
// "Search models", and the key button is the purple main button in both
// themes.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createTheme } from "@mui/material/styles";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import { palette } from "src/theme/palette";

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
import { byokRow, legacyRow } from "./modelListContractFixtures";

// The app's buttons default to the neutral colour (theme defaultProps), so a
// main button is purple only when it asks for the primary colour.
const appTheme = createTheme({
  palette: palette("light"),
  components: { MuiButton: { defaultProps: { color: "inherit" } } },
});

function renderMenu(rows, props = {}, { inDrawer = false, theme } = {}) {
  const anchor = document.createElement("div");
  if (inDrawer) {
    const drawer = document.createElement("div");
    drawer.setAttribute("data-testid", "experiment-drawer");
    drawer.appendChild(anchor);
    document.body.appendChild(drawer);
  } else {
    document.body.appendChild(anchor);
  }
  const onClose = vi.fn();
  render(
    <ShowModelDropdown
      ref={{ current: anchor }}
      open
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
      onConfigOpen={vi.fn()}
      onClose={onClose}
      {...props}
    />,
    theme ? { theme } : undefined,
  );
  return { onClose };
}

const byokOpenai = (name) => byokRow({ model_name: name, providers: "openai" });
const runnable = () => [byokOpenai("gpt-4o"), byokOpenai("gpt-4o-mini")];
const noKey = () =>
  ["gpt-4o", "gpt-4o-mini", "o3", "o4-mini"].map((m) =>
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

const sheetOf = () =>
  screen.getByTestId("model-list-body").closest(".MuiPopover-root");

describe("model list in the drawer at 1440 px", () => {
  beforeEach(() => setPhone(false));
  afterEach(() => {
    cleanup();
    document.body.innerHTML = "";
  });

  it("has a title, a visible Back and Close", () => {
    const h = renderMenu(runnable(), {}, { inDrawer: true });
    const sheet = sheetOf();
    expect(
      within(sheet).getByRole("heading", { name: "Choose a model" }),
    ).toBeInTheDocument();
    const back = within(sheet).getByRole("button", { name: "Back" });
    expect(back).toHaveTextContent("Back");
    fireEvent.click(back);
    expect(h.onClose).toHaveBeenCalledTimes(1);
    expect(
      within(sheet).getByRole("button", { name: "Close" }),
    ).toBeInTheDocument();
  });

  it("closes on a click on the dimmed drawer, not on a click inside it", () => {
    const h = renderMenu(runnable(), {}, { inDrawer: true });
    const sheet = sheetOf();
    fireEvent.click(within(sheet).getByRole("heading"));
    expect(h.onClose).not.toHaveBeenCalled();
    fireEvent.click(sheet);
    expect(h.onClose).toHaveBeenCalledTimes(1);
  });

  it("keeps the sheet open on a click outside while the key form is open", () => {
    const h = renderMenu(
      runnable(),
      { disableClickOutside: true },
      { inDrawer: true },
    );
    fireEvent.click(sheetOf());
    expect(h.onClose).not.toHaveBeenCalled();
  });

  it("marks the picked model", () => {
    renderMenu(runnable(), { value: "gpt-4o" }, { inDrawer: true });
    const picked = screen.getAllByTestId("model-row-picked");
    expect(picked).toHaveLength(1);
    expect(picked[0].closest('[role="menuitem"]')).toHaveTextContent("gpt-4o");
    expect(picked[0].closest('[role="menuitem"]')).not.toHaveTextContent(
      "gpt-4o-mini",
    );
  });

  it("says Search models in its search box", () => {
    renderMenu(runnable(), {}, { inDrawer: true });
    expect(screen.getByPlaceholderText("Search models")).toBeInTheDocument();
    expect(screen.queryByPlaceholderText("Select model")).toBeNull();
  });

  it("makes Add OpenAI key the purple main button", () => {
    renderMenu(
      noKey(),
      { onAddKey: vi.fn(), searchDropdown: true },
      { inDrawer: true, theme: appTheme },
    );
    const button = within(screen.getByTestId("no-key-cta")).getByRole(
      "button",
      { name: "Add OpenAI key" },
    );
    expect(button.className).toMatch(
      /MuiButton-(containedPrimary|colorPrimary)/,
    );
    expect(button.className).not.toMatch(
      /MuiButton-(containedInherit|colorInherit)/,
    );
  });
});

describe("model list on a phone", () => {
  afterEach(() => {
    cleanup();
    setPhone(false);
    document.body.innerHTML = "";
  });

  it("is a bottom sheet with a title, Close and the picked model marked", () => {
    setPhone(true);
    const h = renderMenu(runnable(), { value: "gpt-4o-mini" });
    const sheet = screen.getByTestId("model-sheet");
    expect(
      within(sheet).getByRole("heading", { name: "Choose a model" }),
    ).toBeInTheDocument();
    expect(within(sheet).queryByRole("button", { name: "Back" })).toBeNull();
    const picked = within(sheet).getAllByTestId("model-row-picked");
    expect(picked).toHaveLength(1);
    expect(picked[0].closest('[role="menuitem"]')).toHaveTextContent(
      "gpt-4o-mini",
    );
    fireEvent.click(within(sheet).getByRole("button", { name: "Close" }));
    expect(h.onClose).toHaveBeenCalledTimes(1);
  });
});

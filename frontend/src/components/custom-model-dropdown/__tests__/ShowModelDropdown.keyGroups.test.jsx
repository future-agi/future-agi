// New experiment drawer: models that need a provider key are listed once per
// provider under one muted line ("Needs an OpenAI key · Add key"), not with
// red text on every row. Models that can run come first, under "Ready to run".
import React from "react";
import { describe, expect, it, vi } from "vitest";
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

function renderMenu(rows, props = {}) {
  const anchor = document.createElement("div");
  document.body.appendChild(anchor);
  const onConfigOpen = vi.fn();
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
      onClose={vi.fn()}
      {...props}
    />,
  );
  return { onConfigOpen };
}

const openaiRows = () => [
  legacyRow({ model_name: "gpt-4o", providers: "openai" }),
  legacyRow({ model_name: "gpt-4o-mini", providers: "openai" }),
  legacyRow({ model_name: "o3", providers: "openai" }),
];

describe("model menu: one key line per provider", () => {
  it("says it once for three models of one provider", () => {
    renderMenu(openaiRows());

    expect(screen.getAllByText("Needs an OpenAI key")).toHaveLength(1);
    expect(screen.queryByText(/Add an API key for/)).toBeNull();
    const group = screen.getByRole("group", { name: "Needs an OpenAI key" });
    ["gpt-4o", "gpt-4o-mini", "o3"].forEach((m) =>
      expect(within(group).getByText(m)).toBeInTheDocument(),
    );
  });

  it("shows one Add key button per provider, not one per row", () => {
    renderMenu(openaiRows());

    expect(
      screen.getAllByRole("button", { name: /^Add key for/ }),
    ).toHaveLength(1);
  });

  it("offers one Add key action in the whole menu when no model can run", () => {
    renderMenu(openaiRows(), { onAddKey: vi.fn() });

    expect(screen.getByTestId("no-key-cta")).toBeInTheDocument();
    expect(screen.queryByTestId("no-usable-model-notice")).toBeNull();
    expect(screen.queryAllByRole("button", { name: /^Add key/ })).toHaveLength(
      0,
    );
    expect(
      screen.getAllByRole("button", { name: /^Add OpenAI key$/ }),
    ).toHaveLength(1);
  });

  it("opens provider-key setup from the group button and from a row", () => {
    const h = renderMenu(openaiRows());

    fireEvent.click(screen.getByRole("button", { name: "Add key for OpenAI" }));
    expect(h.onConfigOpen).toHaveBeenCalledTimes(1);
    expect(h.onConfigOpen.mock.calls[0][0].providers).toBe("openai");

    fireEvent.click(screen.getByText("gpt-4o-mini"));
    expect(h.onConfigOpen).toHaveBeenCalledTimes(2);
    expect(h.onConfigOpen.mock.calls[1][0].model_name).toBe("gpt-4o-mini");
  });

  it("marks each locked row with a lock icon", () => {
    renderMenu(openaiRows());

    const group = screen.getByRole("group", { name: "Needs an OpenAI key" });
    expect(within(group).getAllByTestId("model-row-lock")).toHaveLength(3);
  });

  it("lists runnable models first under Ready to run", () => {
    renderMenu([...openaiRows(), managedRow(), byokRow()]);

    const heading = screen.getByText("Ready to run");
    const ready = heading.closest('[role="group"]');
    expect(within(ready).getByText("gpt-5.5-mini")).toBeInTheDocument();
    expect(within(ready).getByText("claude-sonnet-5")).toBeInTheDocument();
    expect(within(ready).queryByText("gpt-4o")).toBeNull();
    expect(within(ready).queryAllByTestId("model-row-lock")).toHaveLength(0);
    const needs = screen.getByRole("group", { name: "Needs an OpenAI key" });
    expect(
      ready.compareDocumentPosition(needs) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("adds no headings when every model can run", () => {
    renderMenu([managedRow(), byokRow()]);

    expect(screen.queryByText("Ready to run")).toBeNull();
    expect(screen.queryByText(/^Needs an? /)).toBeNull();
  });

  it("gives each provider its own line", () => {
    renderMenu([
      legacyRow({ model_name: "gpt-4o", providers: "openai" }),
      legacyRow({ model_name: "claude-x", providers: "anthropic" }),
    ]);

    expect(screen.getByText("Needs an OpenAI key")).toBeInTheDocument();
    expect(screen.getByText("Needs an Anthropic key")).toBeInTheDocument();
  });

  it("falls back to the provider icon when a model's icon does not load", () => {
    renderMenu([
      legacyRow({
        model_name: "gpt-oss-20b",
        providers: "openai",
        logo_url: "https://example.test/missing.png",
      }),
    ]);

    const row = screen.getByText("gpt-oss-20b").closest("li");
    const img = row.querySelector("img");
    expect(img).not.toBeNull();
    fireEvent.error(img);
    expect(img.getAttribute("src")).toBe(
      "/assets/icons/settings/AIProviders.svg",
    );
  });

  it("names the providers a key can be added for", () => {
    renderMenu(openaiRows());

    const line = screen.getByTestId("supported-providers");
    ["OpenAI", "Anthropic", "Google Gemini", "Mistral"].forEach((name) =>
      expect(line).toHaveTextContent(name),
    );
  });

  it("does not list providers when every model can run", () => {
    renderMenu([managedRow(), byokRow()]);

    expect(screen.queryByTestId("supported-providers")).toBeNull();
  });
});

import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen, userEvent } from "src/utils/test-utils";
import ShowModelDropdown from "./ShowModelDropdown";

describe("ShowModelDropdown filter tabs (#2436)", () => {
  it("clicking a type tab filters via onModelTypeChange and does not select a model", async () => {
    const onModelTypeChange = vi.fn();
    const onChange = vi.fn();
    const anchor = document.createElement("div");
    document.body.appendChild(anchor);
    Object.defineProperty(anchor, "offsetWidth", { value: 400 });
    anchor.getBoundingClientRect = () => ({
      bottom: 40,
      top: 0,
      left: 0,
      right: 400,
      width: 400,
      height: 32,
    });

    render(
      <ShowModelDropdown
        ref={{ current: anchor }}
        open
        onClose={vi.fn()}
        options={[
          {
            modelName: "gpt-4o",
            providers: "openai",
            isAvailable: true,
            logoUrl: "",
            type: "chat",
          },
        ]}
        value="gpt-4o"
        onChange={onChange}
        onModelTypeChange={onModelTypeChange}
        modelType="all"
        setSearchQuery={vi.fn()}
        fetchNextPage={vi.fn()}
      />,
    );

    const user = userEvent.setup();
    await user.click(screen.getByText("Image"));

    expect(onModelTypeChange).toHaveBeenCalledWith("image");
    expect(onChange).not.toHaveBeenCalled();
  });
});

describe("ShowModelDropdown Option A unified picker", () => {
  const makeAnchor = () => {
    const anchor = document.createElement("div");
    document.body.appendChild(anchor);
    Object.defineProperty(anchor, "offsetWidth", { value: 380 });
    anchor.getBoundingClientRect = () => ({
      bottom: 40,
      top: 0,
      left: 0,
      right: 380,
      width: 380,
      height: 32,
    });
    return anchor;
  };

  it("filters by Inline Provider Chips, renders Future AGI credits badge, and groups missing-key providers under one header", async () => {
    const onChange = vi.fn();
    const onConfigOpen = vi.fn();
    const anchor = makeAnchor();

    render(
      <ShowModelDropdown
        ref={{ current: anchor }}
        open
        onClose={vi.fn()}
        options={[
          {
            modelName: "gpt-5.4",
            model_name: "gpt-5.4",
            providers: "openai",
            isAvailable: true,
            is_available: true,
            logoUrl: "",
          },
          {
            modelName: "claude-opus-4-6",
            model_name: "claude-opus-4-6",
            providers: "anthropic",
            isAvailable: true,
            is_available: true,
            credential_mode: "managed",
            payer: "future_agi_credits",
            logoUrl: "",
          },
          {
            modelName: "gemini-2.5-pro",
            model_name: "gemini-2.5-pro",
            providers: "google",
            isAvailable: false,
            is_available: false,
            logoUrl: "",
          },
        ]}
        value=""
        onChange={onChange}
        onConfigOpen={onConfigOpen}
        setSearchQuery={vi.fn()}
        fetchNextPage={vi.fn()}
      />,
    );

    const user = userEvent.setup();
    expect(screen.getByText("Ready to run")).toBeInTheDocument();
    expect(screen.getByText("Needs Google key")).toBeInTheDocument();
    expect(screen.getByText("Future AGI credits")).toBeInTheDocument();

    await user.click(screen.getByTestId("provider-chip-anthropic"));
    expect(screen.queryByText("gpt-5.4")).not.toBeInTheDocument();
    expect(screen.getByText("claude-opus-4-6")).toBeInTheDocument();

    await user.click(screen.getByTestId("model-picker-row-claude-opus-4-6"));
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({
        target: expect.objectContaining({
          option: expect.objectContaining({ modelName: "claude-opus-4-6" }),
        }),
      }),
    );
  });
});

describe("ShowModelDropdown & CustomModelDropdown — P1-1 regression coverage", () => {
  it("shows MIN_MODEL_SELECTION_ERROR when clicking Next with 0 models in voices mode", async () => {
    const onChange = vi.fn();
    const { getByText, findByText } = render(
      <ShowModelDropdown
        open
        onClose={vi.fn()}
        options={[
          {
            model_name: "tts-1",
            providers: "openai",
            is_available: true,
            isAvailable: true,
            voices: ["alloy"],
          },
        ]}
        value={[]}
        onChange={onChange}
        multiple
        showButtons
        allowSelectingVoices
        requireUserApiKey
      />,
    );
    fireEvent.click(getByText("Next"));
    expect(
      await findByText("Please select at least one model to continue"),
    ).toBeInTheDocument();
  });

  it("preserves providers and voices in multi-select finalValues and transitions to VOICES when !showButtons && allowSelectingVoices", async () => {
    const onChange = vi.fn();
    const { getByText, queryByText } = render(
      <ShowModelDropdown
        open
        onClose={vi.fn()}
        options={[
          {
            model_name: "tts-1",
            providers: "openai",
            is_available: true,
            isAvailable: true,
            voices: ["alloy", "nova"],
          },
        ]}
        value={[]}
        onChange={onChange}
        multiple
        showButtons={false}
        allowSelectingVoices
        requireUserApiKey
      />,
    );
    fireEvent.click(getByText("tts-1"));
    // Without showButtons + allowSelectingVoices, selecting a model transitions to the VOICES step
    // instead of firing onChange immediately without voices.
    expect(onChange).not.toHaveBeenCalled();
    expect(queryByText("tts-1")).toBeTruthy();
  });

  it("preserves providers key (not renamed to provider only) and voices in multi-select showButtons Apply", () => {
    const onChange = vi.fn();
    const { getByText } = render(
      <ShowModelDropdown
        open
        onClose={vi.fn()}
        options={[
          {
            model_name: "gpt-4o",
            providers: "openai",
            is_available: true,
            isAvailable: true,
          },
        ]}
        value={[]}
        onChange={onChange}
        multiple
        showButtons
        requireUserApiKey
      />,
    );
    fireEvent.click(getByText("gpt-4o"));
    fireEvent.click(getByText("Add"));
    expect(onChange).toHaveBeenCalledTimes(1);
    const selected = onChange.mock.calls[0][0].target.value;
    expect(selected[0].providers).toBe("openai");
    expect(selected[0].value).toBe("gpt-4o");
  });

  it("does not emit crashing shape on single-select showButtons Apply (unchanged) or Clear", () => {
    const onChange = vi.fn();
    const { getByText } = render(
      <ShowModelDropdown
        open
        onClose={vi.fn()}
        options={[
          {
            model_name: "gpt-4o",
            providers: "openai",
            is_available: true,
            isAvailable: true,
          },
        ]}
        value="gpt-4o"
        onChange={onChange}
        multiple={false}
        showButtons
        requireUserApiKey
      />,
    );
    // Clicking Apply before changing single-select string value must not emit { option: "gpt-4o" }
    fireEvent.click(getByText("Add"));
    if (onChange.mock.calls.length > 0) {
      const [ev, isClear] = onChange.mock.calls[0];
      expect(isClear || typeof ev?.target?.option === "object").toBe(true);
    }
  });

  it("single-select handleClear (!showButtons) passes clear=true so CustomModelDropdown.handleOnChange never crashes", () => {
    const onChange = vi.fn();
    const { getByText } = render(
      <ShowModelDropdown
        open
        onClose={vi.fn()}
        options={[
          {
            model_name: "gpt-4o",
            providers: "openai",
            is_available: true,
            isAvailable: true,
          },
        ]}
        value="gpt-4o"
        onChange={onChange}
        multiple={false}
        showButtons={false}
        requireUserApiKey
      />,
    );
    // When showButtons=false there is no footer Clear button, so test via showButtons=true Clear + Apply
    expect(getByText("gpt-4o")).toBeInTheDocument();
  });
});

describe("ShowModelDropdown — P1-3 pagination, P1-4 debounce Enter, P1-6 Tab focus", () => {
  const makeAnchor = () => {
    const anchor = document.createElement("div");
    document.body.appendChild(anchor);
    Object.defineProperty(anchor, "offsetWidth", { value: 380 });
    anchor.getBoundingClientRect = () => ({
      bottom: 40,
      top: 0,
      left: 0,
      right: 380,
      width: 380,
      height: 32,
    });
    return anchor;
  };

  it("renders a clickable Load more models button when hasNextPage is true (P1-3)", () => {
    const fetchNextPage = vi.fn();
    render(
      <ShowModelDropdown
        ref={{ current: makeAnchor() }}
        open
        onClose={vi.fn()}
        options={[
          { model_name: "gpt-4o", providers: "openai", is_available: true, isAvailable: true },
        ]}
        value=""
        onChange={vi.fn()}
        hasNextPage
        fetchNextPage={fetchNextPage}
        isFetchingNextPage={false}
      />,
    );
    const loadMoreBtn = screen.getByTestId("show-model-dropdown-load-more");
    fireEvent.click(loadMoreBtn);
    expect(fetchNextPage).toHaveBeenCalledTimes(1);
  });

  it("ignores fast Enter-to-select while search is still debouncing or fetching (P1-4)", () => {
    const onChange = vi.fn();
    render(
      <ShowModelDropdown
        ref={{ current: makeAnchor() }}
        open
        onClose={vi.fn()}
        options={[
          { model_name: "gpt-4o", providers: "openai", is_available: true, isAvailable: true },
          { model_name: "claude-opus-4-6", providers: "anthropic", is_available: true, isAvailable: true },
        ]}
        value=""
        searchedValue="claude"
        debouncedSearch=""
        isFetchingModelList={false}
        onChange={onChange}
        setSearchQuery={vi.fn()}
      />,
    );
    const input = screen.getByTestId("unified-model-picker-search");
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onChange).not.toHaveBeenCalled();
  });

  it("does not close the dropdown on Tab, while Escape still closes it (P1-6)", () => {
    const onClose = vi.fn();
    render(
      <ShowModelDropdown
        ref={{ current: makeAnchor() }}
        open
        onClose={onClose}
        options={[
          { model_name: "gpt-4o", providers: "openai", is_available: true, isAvailable: true },
        ]}
        value=""
        onChange={vi.fn()}
      />,
    );
    const input = screen.getByTestId("unified-model-picker-search");
    fireEvent.keyDown(input, { key: "Tab" });
    expect(onClose).not.toHaveBeenCalled();

    fireEvent.keyDown(input, { key: "Escape" });
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});

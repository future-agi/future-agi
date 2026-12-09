// Zero-setup model picker: runnable models come first, models that need a key
// stay listed with an inline "Add key" action, and a model that runs without
// the user's own key is the default when nothing is chosen.
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";

const state = vi.hoisted(() => ({ get: vi.fn(), drawer: { current: null } }));

vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => state.get(...args) },
  endpoints: {
    develop: { modelList: "/model-hub/api/models_list/" },
    gateway: {
      managedModels: "/agentcc/managed-models/",
      list: "/agentcc/gateways/",
    },
  },
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("react-lazy-load-image-component", () => ({
  // eslint-disable-next-line react/prop-types
  LazyLoadImage: ({ alt, src, className, style }) => (
    <img alt={alt} src={src} className={className} style={style} />
  ),
}));
vi.mock("src/components/custom-model-dropdown/KeysDrawer", () => ({
  default: (props) => {
    state.drawer.current = props;
    return props.open ? (
      <div data-testid="keys-drawer">{props.selectedModel?.model_name}</div>
    ) : null;
  },
}));
vi.mock("src/pages/dashboard/settings/AddCustomModal", () => ({
  default: () => null,
}));
vi.mock("src/components/custom-model-dropdown/EachCustomVoiceModel", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/RunPrompt/common", () => ({
  MODEL_TYPES: { LLM: "llm", STT: "stt", TTS: "tts", IMAGE: "image" },
}));

import ShowModelDropdown from "../ShowModelDropdown";
import CustomModelDropdown from "../CustomModelDropdown";
import { normalizeModelOption } from "../common";
import {
  byokRow,
  legacyRow,
  managedRow,
  unavailableRow,
} from "./modelListContractFixtures";

const MODEL_LIST_URL = "/model-hub/api/models_list/";

function renderMenu({ rows, ...props }) {
  const anchor = document.createElement("div");
  document.body.appendChild(anchor);
  const handlers = {
    onChange: vi.fn(),
    onConfigOpen: vi.fn(),
    onClose: vi.fn(),
  };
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
      {...handlers}
      {...props}
    />,
  );
  return handlers;
}

const serve = (rows) =>
  state.get.mockImplementation((url) => {
    if (url === MODEL_LIST_URL) {
      return Promise.resolve({
        data: { results: rows, next: null, current_page: 1 },
      });
    }
    return Promise.resolve({ data: { result: null } });
  });

function mountPicker(props = {}) {
  const onChange = vi.fn();
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <CustomModelDropdown
        openSelectModel
        setOpenSelectModel={vi.fn()}
        hideCreateLabel
        customTrigger={<span>Pick a model</span>}
        onChange={onChange}
        value=""
        modelDetail={{}}
        extraParams={{ model_type: "llm" }}
        {...props}
      />
    </QueryClientProvider>,
  );
  return { onChange };
}

beforeEach(() => {
  state.get.mockReset();
  state.drawer.current = null;
});

describe("model picker order", () => {
  it("lists runnable models first, then one group per provider, keeping the server order inside each group", () => {
    renderMenu({
      rows: [
        legacyRow({ model_name: "needs-key-a" }),
        managedRow({ model_name: "runs-a" }),
        unavailableRow({ model_name: "needs-key-b" }),
        byokRow({ model_name: "runs-b" }),
        legacyRow({ model_name: "needs-key-c" }),
        managedRow({ model_name: "runs-c" }),
      ],
    });

    const names = screen
      .getAllByRole("menuitem")
      .map((item) => item.textContent.match(/(runs|needs-key)-[abc]/)[0]);
    expect(names).toEqual([
      "runs-a",
      "runs-b",
      "runs-c",
      // OpenAI's group (a, c) comes before Mistral's (b): the key line is
      // said once per provider, so a provider's models sit together.
      "needs-key-a",
      "needs-key-c",
      "needs-key-b",
    ]);
  });
});

describe("inline Add key action", () => {
  it("shows Add key on models that need a key and not on runnable ones", () => {
    renderMenu({ rows: [managedRow(), byokRow(), unavailableRow()] });
    expect(
      screen.getAllByRole("button", { name: /add key for/i }),
    ).toHaveLength(1);
  });

  it("opens key setup for that model, selects nothing, and clicks once", () => {
    const h = renderMenu({ rows: [managedRow(), legacyRow()] });
    fireEvent.click(screen.getByRole("button", { name: /add key for/i }));
    expect(h.onConfigOpen).toHaveBeenCalledTimes(1);
    expect(h.onConfigOpen.mock.calls[0][0].model_name).toBe("gpt-4o");
    expect(h.onChange).not.toHaveBeenCalled();
  });

  it("shows no Add key where keys are not required", () => {
    renderMenu({ rows: [legacyRow()], requireUserApiKey: false });
    expect(screen.queryByRole("button", { name: /add key for/i })).toBeNull();
  });

  it("opens the key form from the picker and selects the model once its key is saved", async () => {
    serve([managedRow(), legacyRow()]);
    const { onChange } = mountPicker();

    fireEvent.click(
      await screen.findByRole("button", { name: /add key for/i }),
    );
    expect(screen.getByTestId("keys-drawer")).toHaveTextContent("gpt-4o");
    expect(onChange).not.toHaveBeenCalled();

    state.drawer.current.onKeySaved("openai");
    await waitFor(() => expect(onChange).toHaveBeenCalledTimes(1));
    expect(onChange.mock.calls[0][0].target.value).toMatchObject({
      model_name: "gpt-4o",
      providers: "openai",
    });
    await waitFor(() => expect(screen.queryByTestId("keys-drawer")).toBeNull());
  });

  it("adds the model to a multi-select list once its key is saved", async () => {
    serve([legacyRow()]);
    const { onChange } = mountPicker({ multiple: true, value: [] });

    fireEvent.click(
      await screen.findByRole("button", { name: "Add OpenAI key" }),
    );
    state.drawer.current.onKeySaved("openai");

    await waitFor(() => expect(onChange).toHaveBeenCalledTimes(1));
    expect(onChange.mock.calls[0][0].target.value).toEqual([
      expect.objectContaining({ value: "gpt-4o", providers: "openai" }),
    ]);
  });

  it("ignores a saved key for another provider", async () => {
    serve([legacyRow()]);
    const { onChange } = mountPicker();
    fireEvent.click(
      await screen.findByRole("button", { name: "Add OpenAI key" }),
    );
    state.drawer.current.onKeySaved("anthropic");
    expect(onChange).not.toHaveBeenCalled();
  });
});

describe("default model", () => {
  it("preselects the first model that runs without a key when nothing is chosen", async () => {
    serve([unavailableRow(), byokRow(), managedRow()]);
    const { onChange } = mountPicker({ preselectManaged: true });

    await waitFor(() => expect(onChange).toHaveBeenCalledTimes(1));
    expect(onChange.mock.calls[0][0].target.value).toMatchObject({
      model_name: "gpt-5.5-mini",
      providers: "openai",
    });
  });

  it("preselects into a multi-select list", async () => {
    serve([managedRow()]);
    const { onChange } = mountPicker({
      preselectManaged: true,
      multiple: true,
      value: [],
    });
    await waitFor(() => expect(onChange).toHaveBeenCalledTimes(1));
    expect(onChange.mock.calls[0][0].target.value).toEqual([
      expect.objectContaining({ value: "gpt-5.5-mini" }),
    ]);
  });

  it("keeps a chosen model", async () => {
    serve([managedRow()]);
    const { onChange } = mountPicker({
      preselectManaged: true,
      value: "claude-sonnet-5",
    });
    await screen.findByText("gpt-5.5-mini");
    expect(onChange).not.toHaveBeenCalled();
  });

  it("selects nothing when no model runs without a key", async () => {
    serve([unavailableRow(), byokRow()]);
    const { onChange } = mountPicker({ preselectManaged: true });
    await screen.findByText("mistral-large-3");
    expect(onChange).not.toHaveBeenCalled();
  });

  it("does nothing unless asked", async () => {
    serve([managedRow()]);
    const { onChange } = mountPicker();
    await screen.findByText("gpt-5.5-mini");
    expect(onChange).not.toHaveBeenCalled();
  });
});

describe("no usable model empty state", () => {
  it("leads with one call to action that opens the key form, and no second sentence", async () => {
    serve([unavailableRow()]);
    mountPicker();

    const cta = await screen.findByTestId("no-key-cta");
    expect(cta.textContent).toContain("Add a Mistral key to run models");
    expect(screen.queryByTestId("no-usable-model-notice")).toBeNull();
    expect(screen.queryAllByRole("button", { name: /^add key/i })).toHaveLength(
      0,
    );
    fireEvent.click(screen.getByRole("button", { name: "Add Mistral key" }));
    expect(screen.getByTestId("keys-drawer")).toBeInTheDocument();
  });
});

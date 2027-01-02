import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  axiosGet: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.axiosGet },
  endpoints: {
    develop: { modelList: "/models" },
  },
}));

vi.mock("./KeysDrawer", () => ({ default: () => null }));
vi.mock("src/pages/dashboard/settings/AddCustomModal", () => ({
  default: () => null,
}));

import CustomModelDropdown from "./CustomModelDropdown";

describe("CustomModelDropdown — P1-1 searchDropdown & single-select safety", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.axiosGet.mockResolvedValue({
      data: {
        results: [
          {
            model_name: "gpt-4o",
            providers: "openai",
            is_available: true,
          },
          {
            model_name: "claude-sonnet-4-6",
            providers: "anthropic",
            is_available: true,
          },
        ],
        next: null,
        current_page: 1,
      },
    });
  });

  it("displays comma-joined selected model names and Search Model label in searchDropdown + multiple mode", () => {
    render(
      <CustomModelDropdown
        searchDropdown
        multiple
        value={[
          { id: "1", value: "gpt-4o", providers: "openai" },
          { id: "2", value: "claude-sonnet-4-6", providers: "anthropic" },
        ]}
        onChange={vi.fn()}
      />,
    );
    const input = screen.getByLabelText("Search Model");
    expect(input).toHaveValue("gpt-4o, claude-sonnet-4-6");
  });

  it("clears single-select model cleanly without crashing when Clear + Apply is clicked with showButtons", async () => {
    const onChange = vi.fn();
    render(
      <CustomModelDropdown
        value="gpt-4o"
        modelDetail={{ model_name: "gpt-4o", providers: "openai" }}
        showButtons
        openSelectModel
        onChange={onChange}
      />,
    );
    fireEvent.click(await screen.findByText("Clear"));
    fireEvent.click(screen.getByText("Add"));
    expect(onChange).toHaveBeenCalledWith({
      target: {
        value: {
          model_name: "",
          providers: "",
          isAvailable: false,
          logoUrl: "",
          id: "",
          type: "",
        },
      },
    });
  });
});

import ModelButtonField from "./ModelButtonField";

describe("ModelButtonField — P2-2/P2-3 disabledClick hover preservation", () => {
  it("keeps button hoverable (not native disabled) when disabledClick is true while ignoring clicks", () => {
    const setOpenDropdown = vi.fn();
    render(
      <ModelButtonField
        value="gpt-4o"
        modelDetail={{ model_name: "gpt-4o", providers: "openai" }}
        disabledClick
        disabledHover={false}
        openDropdown={false}
        setOpenDropdown={setOpenDropdown}
        buttonTitle="Select Model"
      />,
    );
    const btn = screen.getByRole("button");
    expect(btn).not.toBeDisabled();
    expect(btn).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(btn);
    expect(setOpenDropdown).not.toHaveBeenCalled();
  });
});

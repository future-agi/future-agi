/* eslint-disable react/prop-types */
// A TTS / Image prompt card picks how {{...}} is filled: Jinja until one is
// picked (as the server reads a card without a format), or Mustache. The pick
// is saved on the card's configuration and sets the editor's highlighting.
import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useForm } from "react-hook-form";
import ConfigureStepTTSItem from "../ConfigureStepTTSItem";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock(
  "src/components/custom-model-dropdown/CustomModelDropdownControl",
  () => ({
    default: () => null,
  }),
);
vi.mock("../NewModelRenderWithParamsTool", () => ({ default: () => null }));
vi.mock("../../../RunPrompt/Components/PromptTTSInput", () => ({
  default: ({ jinjaMode }) => (
    <div data-testid="prompt-input" data-jinja={String(Boolean(jinjaMode))} />
  ),
}));

let latestValues = null;

function Harness({ configuration }) {
  const { control, setValue, getValues, watch } = useForm({
    defaultValues: {
      promptConfig: [
        {
          experimentType: "tts",
          model: [],
          messages: [{ role: "user", content: [{ type: "text", text: "" }] }],
          configuration,
        },
      ],
    },
  });
  latestValues = getValues;
  return (
    <ConfigureStepTTSItem
      index={0}
      field={{ id: "f0" }}
      allColumns={[]}
      setValue={setValue}
      clearErrors={() => {}}
      errors={{}}
      watch={watch}
      control={control}
      jsonSchemas={{}}
      getValues={getValues}
      unregister={() => {}}
      totalPrompts={1}
      remove={() => {}}
      watchModelType="tts"
      derivedVariables={{}}
    />
  );
}

afterEach(() => {
  cleanup();
  latestValues = null;
});

describe("ConfigureStepTTSItem template format", () => {
  it("shows Jinja without writing a format to the card", () => {
    render(<Harness configuration={{ toolChoice: "auto", tools: [] }} />);
    expect(screen.getByText("Jinja")).toBeTruthy();
    expect(screen.getByTestId("prompt-input").dataset.jinja).toBe("true");
    expect(
      latestValues("promptConfig.0.configuration.template_format"),
    ).toBeUndefined();
  });

  it("saves a Mustache pick on the card and turns off Jinja mode", () => {
    render(<Harness configuration={{ toolChoice: "auto", tools: [] }} />);
    fireEvent.click(screen.getByRole("button", { name: /Jinja/ }));
    fireEvent.click(screen.getByText("Mustache"));
    expect(latestValues("promptConfig.0.configuration")).toEqual({
      toolChoice: "auto",
      tools: [],
      template_format: "mustache",
    });
    expect(screen.getByTestId("prompt-input").dataset.jinja).toBe("false");
  });

  it("shows the format a saved card already has", () => {
    render(
      <Harness
        configuration={{
          toolChoice: "auto",
          tools: [],
          template_format: "jinja",
        }}
      />,
    );
    expect(screen.getByRole("button", { name: /Jinja/ })).toBeTruthy();
    expect(screen.getByTestId("prompt-input").dataset.jinja).toBe("true");
  });
});

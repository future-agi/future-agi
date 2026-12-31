/* eslint-disable react/prop-types -- stand-ins take the real components' props */
// The drawer's "Use Cases" filter and the custom eval form's tags use the
// categories of the Evaluations page, and keep the tags an eval already has.
import React from "react";
import { createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useForm } from "react-hook-form";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { render, screen, userEvent } from "src/utils/test-utils";
import { EVAL_TAGS } from "src/sections/evals/constant";

const formTheme = createTheme({
  palette: palette("light"),
  typography,
  spacing: (factor) => `${0.25 * factor}rem`,
});

const h = vi.hoisted(() => ({ setFormValues: vi.fn() }));

vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: {
    get: vi.fn(() => Promise.resolve({ data: { result: { functions: [] } } })),
    post: vi.fn(),
  },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/FromSearchSelectField", () => ({
  FormSearchSelectFieldControl: () => null,
}));
vi.mock(
  "src/components/custom-model-dropdown/CustomModelDropdownControl",
  () => ({ default: () => null }),
);
vi.mock("src/components/ConfigureApiKeysModal/ConfigureKeysModal", () => ({
  default: () => null,
}));
vi.mock("../CustomEvalsPlayground", () => ({ default: () => null }));
vi.mock("../ExpandedRulePrompt", () => ({ default: () => null }));
vi.mock("../context/EvaluationContext", () => ({
  useEvaluationContext: () => ({
    module: "dataset",
    formValues: null,
    setFormValues: h.setFormValues,
    setVisibleSection: vi.fn(),
    setIsDirty: vi.fn(),
    setSelectedEval: vi.fn(),
    setPlaygroundEvaluation: vi.fn(),
  }),
}));

import CategoryButtons from "../CategoryButtons";
import CustomEvalsForm from "../CustomEvalsForm";
import Evaluations from "../sections/Evaluations";

const button = (name) => screen.getByRole("button", { name });

beforeEach(() => vi.clearAllMocks());

describe("CategoryButtons", () => {
  it("shows every category, selected by any tag it covers", async () => {
    const onToggle = vi.fn();
    render(<CategoryButtons tags={["RED_TEAMING"]} onToggle={onToggle} />);

    expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual(
      EVAL_TAGS.map((category) => category.label),
    );
    expect(button("Security & Red Teaming")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(button("Sales")).toHaveAttribute("aria-pressed", "false");

    await userEvent.click(button("Sales"));
    expect(onToggle).toHaveBeenCalledWith(
      EVAL_TAGS.find((category) => category.value === "SALES"),
    );
  });

  it("can be read only", () => {
    render(<CategoryButtons tags={[]} onToggle={vi.fn()} disabled />);
    expect(button("Sales")).toBeDisabled();
  });
});

describe("the Use Cases filter", () => {
  const Harness = () => {
    const { control, setValue, watch } = useForm({
      defaultValues: { selectedUseCases: [] },
    });
    return (
      <>
        <output>{watch("selectedUseCases").join(",")}</output>
        <Evaluations control={control} setValue={setValue} />
      </>
    );
  };

  it("asks for the category, and stops asking when it is unpicked", async () => {
    render(<Harness />);
    const asked = screen.getByRole("status");

    await userEvent.click(button("Security & Red Teaming"));
    await userEvent.click(button("Sales"));
    expect(asked).toHaveTextContent("SECURITY_RED_TEAMING,SALES");

    await userEvent.click(button("Security & Red Teaming"));
    expect(asked).toHaveTextContent(/^SALES$/);
  });
});

describe("the custom eval form's tags", () => {
  const savedTags = (...values) =>
    values.map((value) => ({ key: value, value }));
  const formTags = () =>
    h.setFormValues.mock.calls.at(-1)[0].tags.map((tag) => tag.value);

  it("keep what the eval has, and change only the clicked category", async () => {
    render(
      <CustomEvalsForm
        isEvalConfig
        onClose={vi.fn()}
        evalsData={{
          templateType: "Llm",
          name: "polite",
          criteria: "Is {{text}} polite?",
          outputType: "Pass/Fail",
          config: { model: "gpt-4o", config: {}, reverseOutput: false },
          choices: [],
          multiChoice: false,
          description: "",
          tags: savedTags("Red Teaming", "refunds", "security"),
        }}
      />,
      { theme: formTheme },
    );
    expect(button("Security & Red Teaming")).toHaveAttribute(
      "aria-pressed",
      "true",
    );

    await userEvent.click(button("Sales"));
    expect(formTags()).toEqual(["Red Teaming", "refunds", "security", "SALES"]);

    await userEvent.click(button("Security & Red Teaming"));
    expect(formTags()).toEqual(["refunds", "SALES"]);
  });
});

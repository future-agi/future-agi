import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { useForm } from "react-hook-form";
import { render } from "src/utils/test-utils";
import CustomModelDropdownControl from "src/components/custom-model-dropdown/CustomModelDropdownControl";
import { defaultTextColumn } from "../A2aRunForm";
import { stripBlankThresholds } from "../StepperComponentExperiment/EvaluationStepExperimentCreation";
import { parseUploadedResults } from "../uploadResultsModel";

vi.mock(
  "src/components/custom-model-dropdown/CustomModelDropdown",
  () => ({
    default: ({ value, onChange }) => (
      <button
        type="button"
        data-testid="mock-model-add"
        onClick={() =>
          onChange({
            target: {
              value: [
                ...(value ?? []).map((m) => ({
                  value: m.value,
                  model_name: m.value,
                  label: m.value,
                })),
                {
                  value: "gpt-4.1-mini",
                  model_name: "gpt-4.1-mini",
                  label: "gpt-4.1-mini",
                },
              ],
            },
          })
        }
      >
        Add model
      </button>
    ),
  }),
);

describe("Experiment live-audit permutation fixes", () => {
  it("preserves runId and ranWith on both Controller and rest.onChange when adding a model in Edit mode", () => {
    let latest = null;
    let callbackModels = null;
    const ranWith = { promptVersion: "v1", model: "gpt-4o-mini" };
    function FormHost() {
      const { control, watch, setValue } = useForm({
        defaultValues: {
          promptConfig: [
            {
              model: [
                {
                  value: "gpt-4o-mini",
                  runId: "run-existing-a",
                  ranWith,
                },
              ],
            },
          ],
        },
      });
      latest = watch("promptConfig.0.model");
      return (
        <CustomModelDropdownControl
          fieldName="model"
          fieldPrefix="promptConfig.0"
          modelObjectKey={null}
          multiple
          control={control}
          onChange={(e) => {
            callbackModels = e?.target?.value ?? [];
            setValue("promptConfig.0.model", callbackModels);
          }}
        />
      );
    }

    render(<FormHost />);
    fireEvent.click(screen.getByTestId("mock-model-add"));
    expect(latest).toHaveLength(2);
    expect(callbackModels).toHaveLength(2);
    expect(latest[0]).toMatchObject({
      value: "gpt-4o-mini",
      runId: "run-existing-a",
      ranWith,
    });
    expect(callbackModels[0]).toMatchObject({
      value: "gpt-4o-mini",
      runId: "run-existing-a",
      ranWith,
    });
    expect(latest[1]).toMatchObject({ value: "gpt-4.1-mini" });
    expect(latest[1].runId).toBeUndefined();
  });

  it("defaults A2A text column to question or prompt_text and ignores JSON conversation columns", () => {
    expect(
      defaultTextColumn([
        { id: "c1", name: "case_id", data_type: "text" },
        { id: "c2", name: "question", data_type: "text" },
        { id: "c3", name: "expected_answer", data_type: "text" },
      ]),
    ).toBe("c2");

    expect(
      defaultTextColumn([
        { id: "c0", name: "conversation", data_type: "json" },
        { id: "c1", name: "ticket_ref", data_type: "text" },
        { id: "c2", name: "prompt_text", data_type: "text" },
        { id: "c3", name: "expected_output", data_type: "text" },
      ]),
    ).toBe("c2");

    // A JSON conversation marked role "input" must not displace a valid text question,
    // and a leading JSON column must not win over an available text column.
    expect(
      defaultTextColumn([
        { id: "c0", name: "conversation", data_type: "json", role: "input" },
        { id: "c1", name: "question", data_type: "text" },
      ]),
    ).toBe("c1");

    expect(
      defaultTextColumn([
        { id: "c0", name: "payload", data_type: "json" },
        { id: "c1", name: "case_id", data_type: "text" },
      ]),
    ).toBe("c1");
  });

  it("strips blank thresholds from both top-level config and nested run_config", () => {
    expect(
      stripBlankThresholds({
        threshold: "   ",
        pass_threshold: "",
        model: "gpt-4o",
        run_config: {
          pass_threshold: "  ",
          threshold: null,
          agent_mode: "fast",
        },
      }),
    ).toEqual({
      model: "gpt-4o",
      run_config: { agent_mode: "fast" },
    });

    expect(
      stripBlankThresholds({
        pass_threshold: 0.75,
        run_config: { pass_threshold: "0.8", agent_mode: "fast" },
      }),
    ).toEqual({
      pass_threshold: 0.75,
      run_config: { pass_threshold: "0.8", agent_mode: "fast" },
    });
  });

  it("accepts row_id in UI uploaded JSONL results alongside example_id and id", () => {
    const rowId = "a0000000-0000-4000-8000-000000000001";
    const parsed = parseUploadedResults(
      JSON.stringify({ row_id: rowId, output: "hello" }),
    );
    expect(parsed.error).toBeNull();
    expect(parsed.items).toHaveLength(1);
    expect(parsed.items[0].row).toEqual({ id: rowId });
  });
});

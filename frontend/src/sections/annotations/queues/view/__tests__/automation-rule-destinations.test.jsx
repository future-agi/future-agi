import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import RuleDestinationFields from "../rule-destination-fields";

vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({
    data: [{ datasetId: "dataset", name: "Training data" }],
  }),
  useGetDatasetColumns: () => ({
    data: [{ id: "input-column", name: "Prompt", source: "others" }],
  }),
}));

describe("rule sampling and destination fields", () => {
  it("exposes bounded sampling including zero", () => {
    const onChange = vi.fn();
    render(
      <RuleDestinationFields
        value={{ destination: "queue", sampling_rate: 100 }}
        onChange={onChange}
        sourceType="trace"
      />,
    );
    const sampling = screen.getByRole("spinbutton", {
      name: "Sampling rate (%)",
    });
    expect(sampling).toHaveAttribute("min", "0");
    expect(sampling).toHaveAttribute("max", "100");
    fireEvent.change(sampling, { target: { value: "0" } });
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({ sampling_rate: 0 }),
    );
  });

  it("can choose dataset routing independently of a queue", () => {
    const onChange = vi.fn();
    render(
      <RuleDestinationFields
        value={{ destination: "queue", sampling_rate: 100 }}
        onChange={onChange}
        sourceType="observation_span"
      />,
    );
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Destination" }));
    fireEvent.click(screen.getByRole("option", { name: "Dataset" }));
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({ destination: "dataset" }),
    );
  });

  it("maps dataset columns to span input and output", () => {
    const onChange = vi.fn();
    render(
      <RuleDestinationFields
        value={{
          destination: "dataset",
          sampling_rate: 25,
          dataset: "dataset",
          column_span_mapping: [],
        }}
        onChange={onChange}
        sourceType="observation_span"
      />,
    );
    fireEvent.mouseDown(
      screen.getByRole("combobox", { name: "Prompt source" }),
    );
    fireEvent.click(screen.getByRole("option", { name: "Span output" }));
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({
        column_span_mapping: [
          { column_id: "input-column", span_field: "output" },
        ],
      }),
    );
  });
});

import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import TaskSourceSelector from "../TaskSourceSelector";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {},
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const DATASET_ID = "22222222-2222-4222-8222-222222222222";

describe("TaskSourceSelector", () => {
  it("offers only live trace traffic for a new task", () => {
    render(<TaskSourceSelector sourceType="trace" datasets={[]} />);

    expect(screen.getAllByRole("tab")).toHaveLength(1);
    expect(
      screen.getByRole("tab", { name: "Live trace traffic" }),
    ).toHaveAttribute("aria-selected", "true");
    expect(
      screen.queryByRole("tab", { name: "Dataset" }),
    ).not.toBeInTheDocument();
  });

  it("still shows the source of an existing dataset task", () => {
    render(
      <TaskSourceSelector
        sourceType="dataset"
        datasetId={DATASET_ID}
        datasetName="Support Golden Set"
        datasets={[]}
        locked
      />,
    );

    expect(screen.getByRole("tab", { name: "Dataset" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(
      screen.getByRole("tab", { name: "Live trace traffic" }),
    ).toBeDisabled();
    const picker = screen.getByRole("combobox");
    expect(picker).toHaveValue(DATASET_ID);
    expect(picker).toBeDisabled();
    expect(
      screen.getByRole("option", { name: "Support Golden Set" }),
    ).toBeInTheDocument();
  });
});

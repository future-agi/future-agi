/* eslint-disable react/prop-types */
import React from "react";
import { useForm } from "react-hook-form";
import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import TaskProjectField from "../TaskProjectField";

const PROJECT = "9b2f0c1e-8d7a-4c3b-9e6f-1a2b3c4d5e6f";

function Field({ options }) {
  const { control } = useForm({ defaultValues: { project: PROJECT } });
  return (
    <TaskProjectField control={control} options={options} onChange={() => {}} />
  );
}

describe("Create task Project picker shows names, not project IDs", () => {
  it("shows the project name once the list has it", () => {
    render(<Field options={[{ value: PROJECT, label: "Support bot" }]} />);
    expect(screen.getByLabelText(/Project/)).toHaveValue("Support bot");
  });

  it("says the project is loading while the list is empty", () => {
    render(<Field options={[]} />);
    const input = screen.getByLabelText(/Project/);
    expect(input).toHaveValue("Loading project…");
    expect(input.value).not.toContain(PROJECT);
  });

  it("says the project was not found when the list lacks it", () => {
    render(<Field options={[{ value: "other", label: "Other bot" }]} />);
    const input = screen.getByLabelText(/Project/);
    expect(input).toHaveValue("Project not found");
    expect(input.value).not.toContain(PROJECT);
  });
});

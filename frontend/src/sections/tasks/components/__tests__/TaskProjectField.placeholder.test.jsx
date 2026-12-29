/* eslint-disable react/prop-types */
import React from "react";
import { useForm } from "react-hook-form";
import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import TaskProjectField from "../TaskProjectField";

function Field(props) {
  const { control } = useForm({ defaultValues: { project: "" } });
  return (
    <TaskProjectField
      control={control}
      options={props.options ?? []}
      onChange={() => {}}
      {...props}
    />
  );
}

describe("Create task Project picker before a choice", () => {
  it("shows a placeholder instead of a blank box", () => {
    render(<Field options={[{ value: "p1", label: "Alpha" }]} />);
    expect(screen.getByPlaceholderText("Choose a project")).toBeVisible();
  });

  it("is disabled, with the reason as its placeholder, when there are none", () => {
    render(<Field options={[]} disabled disabledReason="No projects yet" />);
    const input = screen.getByPlaceholderText("No projects yet");
    expect(input).toBeDisabled();
  });

  it("stays enabled when projects exist", () => {
    render(<Field options={[{ value: "p1", label: "Alpha" }]} />);
    expect(screen.getByPlaceholderText("Choose a project")).toBeEnabled();
  });
});

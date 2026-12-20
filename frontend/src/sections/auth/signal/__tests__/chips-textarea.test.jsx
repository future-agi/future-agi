/* eslint-disable react/prop-types */
import React, { useState } from "react";
import { useForm } from "react-hook-form";
import { describe, expect, it, vi } from "vitest";

import { fireEvent, render, screen, userEvent } from "src/utils/test-utils";

import { ChipGroup, RHFChipGroup, RHFTextArea, TextArea } from "../parts";

const STAGES = [
  { value: "exploring", label: "Exploring" },
  { value: "prototype", label: "Prototype" },
  { value: "production", label: "In production" },
];

function Chips({ initial = "", error }) {
  const [value, setValue] = useState(initial);
  return (
    <ChipGroup
      label="Where is it today?"
      name="stage"
      options={STAGES}
      value={value}
      onChange={setValue}
      error={error}
    />
  );
}

describe("Signal ChipGroup", () => {
  it("is a labelled radio group with one selection", async () => {
    const user = userEvent.setup();
    render(<Chips />);
    const group = screen.getByRole("radiogroup", {
      name: "Where is it today?",
    });
    expect(group).toHaveClass("sg-chips");
    const radios = screen.getAllByRole("radio");
    expect(radios).toHaveLength(3);
    radios.forEach((r) => expect(r).toHaveAttribute("name", "stage"));

    await user.click(screen.getByLabelText("Prototype"));
    expect(screen.getByLabelText("Prototype")).toBeChecked();
    expect(screen.getByText("Prototype")).toHaveClass("sg-chip", "on");

    await user.click(screen.getByLabelText("In production"));
    expect(screen.getByLabelText("In production")).toBeChecked();
    expect(screen.getByLabelText("Prototype")).not.toBeChecked();
    expect(screen.getByText("Prototype")).not.toHaveClass("on");
    expect(screen.getAllByRole("radio").filter((r) => r.checked)).toHaveLength(
      1,
    );
  });

  it("moves the selection with the arrow keys", async () => {
    const user = userEvent.setup();
    render(<Chips initial="exploring" />);
    screen.getByLabelText("Exploring").focus();
    await user.keyboard("{ArrowRight}");
    expect(screen.getByLabelText("Prototype")).toBeChecked();
    expect(screen.getByText("Prototype")).toHaveClass("on");
    expect(screen.getByText("Exploring")).not.toHaveClass("on");
  });

  it("links the error to the group", () => {
    render(<Chips error="Pick one." />);
    const group = screen.getByRole("radiogroup");
    const msg = screen.getByText("Pick one.");
    expect(msg).toHaveClass("sg-help", "err");
    expect(group).toHaveAttribute("aria-describedby", msg.id);
    expect(group).toHaveAttribute("aria-invalid", "true");
  });

  it("has no description without an error", () => {
    render(<Chips />);
    expect(screen.getByRole("radiogroup")).not.toHaveAttribute(
      "aria-describedby",
    );
  });
});

function Area({ maxChars = 200, error, onChangeSpy }) {
  const [value, setValue] = useState("");
  return (
    <TextArea
      label="What do you want to build?"
      hint="Required."
      maxChars={maxChars}
      value={value}
      error={error}
      onChange={(v) => {
        onChangeSpy?.(v);
        setValue(v);
      }}
    />
  );
}

describe("Signal TextArea", () => {
  it("shows a live code-point counter next to the label", () => {
    render(<Area />);
    const box = screen.getByRole("textbox", {
      name: "What do you want to build?",
    });
    const counter = screen.getByText("0/200");
    expect(counter).toHaveClass("sg-count");
    expect(counter).toHaveAttribute("aria-live", "polite");
    fireEvent.change(box, { target: { value: "hi 👋👋" } });
    // 5 code points, 7 UTF-16 units.
    expect(screen.getByText("5/200")).toBeInTheDocument();
    expect(box).toHaveAttribute("aria-describedby");
    expect(
      document.getElementById(box.getAttribute("aria-describedby")),
    ).toHaveTextContent("Required.");
  });

  it("cuts input at maxChars code points, with no maxlength", () => {
    const spy = vi.fn();
    render(<Area maxChars={5} onChangeSpy={spy} />);
    const box = screen.getByRole("textbox");
    expect(box).not.toHaveAttribute("maxlength");
    fireEvent.change(box, { target: { value: "😀😀😀😀😀😀" } });
    expect(spy).toHaveBeenLastCalledWith("😀😀😀😀😀");
    expect(box.value).toBe("😀😀😀😀😀");
    expect(box.value.length).toBe(10);
    expect(screen.getByText("5/5")).toBeInTheDocument();
    // Typing on when already full keeps the text at the limit.
    fireEvent.change(box, { target: { value: "😀😀😀😀😀x" } });
    expect(box.value).toBe("😀😀😀😀😀");
    expect(screen.getByText("5/5")).toBeInTheDocument();
  });

  it("shows the error state", () => {
    render(<Area error="Tell us what you're building." />);
    const box = screen.getByRole("textbox");
    expect(box.parentElement).toHaveClass("sg-input", "area", "err");
    expect(box).toHaveAttribute("aria-invalid", "true");
    const msg = screen.getByText("Tell us what you're building.");
    expect(msg).toHaveClass("sg-help", "err");
    expect(box).toHaveAttribute("aria-describedby", msg.id);
    expect(screen.queryByText("Required.")).toBeNull();
  });
});

function Form({ onValues }) {
  const { control, watch } = useForm({
    defaultValues: { building: "", stage: "" },
  });
  onValues(watch());
  return (
    <>
      <RHFTextArea
        control={control}
        name="building"
        label="Building"
        maxChars={3}
      />
      <RHFChipGroup
        control={control}
        name="stage"
        label="Stage"
        options={STAGES}
      />
    </>
  );
}

describe("Signal RHF wrappers", () => {
  it("write the cut text and the picked value into the form", async () => {
    const user = userEvent.setup();
    const onValues = vi.fn();
    render(<Form onValues={onValues} />);
    fireEvent.change(screen.getByRole("textbox", { name: "Building" }), {
      target: { value: "abcd" },
    });
    await user.click(screen.getByLabelText("In production"));
    expect(onValues).toHaveBeenLastCalledWith({
      building: "abc",
      stage: "production",
    });
    expect(screen.getByText("3/3")).toBeInTheDocument();
    expect(screen.getByLabelText("In production")).toBeChecked();
  });
});

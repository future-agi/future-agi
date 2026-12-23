import React, { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import QuestionEditor from "../QuestionEditor";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const theme = createTheme({ palette: palette("light") });
const PRESET = ["Where is my order", "Refunds and returns", "Something else"];

function Editor(props) {
  const [value, setValue] = useState({
    question: "Why did the customer get in touch?",
    answerType: "yes_no",
    categories: [],
    definitions: {},
  });
  return (
    <ThemeProvider theme={theme}>
      <QuestionEditor index={0} value={value} onChange={setValue} {...props} />
    </ThemeProvider>
  );
}

describe("a Categories question in the hub's composer", () => {
  it("starts from the preset labels, as deletable chips", () => {
    render(<Editor chips presetLabels={PRESET} noun="session" />);
    fireEvent.click(screen.getByRole("button", { name: "Categories" }));
    const labels = screen.getByRole("group", { name: "Labels" });
    PRESET.forEach((label) =>
      expect(within(labels).getByText(label)).toBeInTheDocument(),
    );
    // Backspace on a focused chip deletes it, as a chip's × does.
    const label = within(labels).getByText("Something else");
    fireEvent.keyUp(label.closest(".MuiChip-root"), { key: "Backspace" });
    expect(within(labels).queryByText("Something else")).toBeNull();
  });

  it("adds a label on Enter and says how labels are used", async () => {
    render(<Editor chips presetLabels={PRESET} noun="session" />);
    fireEvent.click(screen.getByRole("button", { name: "Categories" }));
    const box = screen.getByRole("textbox", { name: "Add a label" });
    fireEvent.change(box, { target: { value: "Billing and payment" } });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(screen.getByText("Billing and payment")).toBeInTheDocument();
    expect(box).toHaveValue("");
    fireEvent.mouseOver(screen.getByLabelText("How labels are used"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Up to 10 labels. Each session gets exactly one. Jev can say it is unsure.",
    );
  });

  it("keeps the rows with definitions, and no preset, outside the hub", () => {
    render(<Editor />);
    fireEvent.click(screen.getByRole("button", { name: "Categories" }));
    expect(screen.queryByRole("group", { name: "Labels" })).toBeNull();
    expect(
      screen.getByRole("textbox", { name: "Add category" }),
    ).toBeInTheDocument();
  });

  it("leaves unset definitions empty for prototype-named labels in both modes", () => {
    const { unmount } = render(<Editor />);
    fireEvent.click(screen.getByRole("button", { name: "Categories" }));
    const addBox = screen.getByRole("textbox", { name: "Add category" });
    fireEvent.change(addBox, { target: { value: "constructor" } });
    fireEvent.keyDown(addBox, { key: "Enter" });
    fireEvent.change(addBox, { target: { value: "toString" } });
    fireEvent.keyDown(addBox, { key: "Enter" });

    expect(
      screen.getByRole("textbox", { name: "Definition for constructor" }),
    ).toHaveValue("");
    expect(
      screen.getByRole("textbox", { name: "Definition for toString" }),
    ).toHaveValue("");

    unmount();

    render(<Editor chips noun="session" />);
    fireEvent.click(screen.getByRole("button", { name: "Categories" }));
    const chipBox = screen.getByRole("textbox", { name: "Add a label" });
    fireEvent.change(chipBox, { target: { value: "constructor" } });
    fireEvent.keyDown(chipBox, { key: "Enter" });
    const chip = screen.getByText("constructor").closest(".MuiChip-root");
    expect(chip).toHaveAttribute("title", "constructor");
  });
});

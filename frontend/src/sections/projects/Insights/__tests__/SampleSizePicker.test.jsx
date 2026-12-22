import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import SampleSizePicker from "../SampleSizePicker";
import { sampleShareTip, topicCostNote } from "../insightsScope";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const theme = createTheme({ palette: palette("light"), typography });
const SIZES = [50, 100, 300, 500, 1000];

const renderPicker = (props = {}) => {
  const onChange = vi.fn();
  render(
    <ThemeProvider theme={theme}>
      <SampleSizePicker
        value={300}
        options={SIZES}
        total={15000}
        unit="sessions"
        onChange={onChange}
        {...props}
      />
    </ThemeProvider>,
  );
  return onChange;
};

describe("the hub's New report sample", () => {
  it("is one big number that opens the sizes to read", () => {
    const onChange = renderPicker();
    const button = screen.getByRole("button", {
      name: "Sample size: 300 sessions",
    });
    expect(button).toHaveTextContent("300sessions");
    fireEvent.click(button);
    const menu = screen.getByRole("menu", { name: "Sample" });
    expect(
      within(menu).getByText("How many sessions to read (10 to 1,000)"),
    ).toBeInTheDocument();
    const sizes = within(menu).getAllByRole("menuitem");
    expect(sizes.map((size) => size.textContent)).toEqual([
      "50",
      "100",
      "300",
      "500",
      "1,000",
    ]);
    expect(sizes[2]).toHaveClass("Mui-selected");
    fireEvent.click(sizes[4]);
    expect(onChange).toHaveBeenCalledWith(1000);
  });

  it("says what share of the scope it reads, and how they are picked", async () => {
    renderPicker();
    fireEvent.mouseOver(
      screen.getByRole("button", { name: "Sample size: 300 sessions" }),
    );
    expect(
      await screen.findByText("Reads 2% of them, picked at random"),
    ).toBeInTheDocument();
  });

  it("reads every one of a scope no bigger than the sample", () => {
    renderPicker({ total: 120 });
    const button = screen.getByRole("button", {
      name: "Sample size: 120 sessions",
    });
    expect(button).toHaveTextContent("120sessions · all");
    fireEvent.click(button);
    const items = within(screen.getByRole("menu")).getAllByRole("menuitem");
    // 300 and up read all 120.
    expect(items[2]).toHaveTextContent("300all");
    expect(items[1]).toHaveTextContent(/^100$/);
  });

  // A map selection hands over a sample of its sessions (142 of 12,551):
  // reading every one handed over is not reading all of the selection.
  it("never calls the rows of a larger selection all", () => {
    renderPicker({ total: 142, handedOver: true, ofTotal: 12551 });
    const button = screen.getByRole("button", {
      name: "Sample size: 142 sessions",
    });
    expect(button).toHaveTextContent("142sessions");
    expect(button).not.toHaveTextContent("all");
    fireEvent.click(button);
    const items = within(screen.getByRole("menu")).getAllByRole("menuitem");
    expect(items[2]).toHaveTextContent(/^300$/);
  });

  it("says by its label why a topic's report costs more than Topics", () => {
    renderPicker({ costNote: "Why it costs more than Topics: …" });
    expect(
      screen.getByRole("img", { name: "Why it costs more than Topics: …" }),
    ).toBeInTheDocument();
  });
});

describe("the sample's words", () => {
  it.each([
    [{ sampleSize: 300, total: 15000 }, "Reads 2% of them, picked at random"],
    [
      { sampleSize: 50, total: 15000 },
      "Reads under 1% of them, picked at random",
    ],
    [{ sampleSize: 300, total: 300 }, "Reads every one"],
    [
      { sampleSize: 300, total: 1000, handedOver: true },
      "Reads 30% of them, spread evenly",
    ],
    [
      { sampleSize: 300, total: 1000, isLowerBound: true },
      "Reads at most 30% of them, picked at random",
    ],
    // Before there is a count the tooltip says nothing.
    [{ sampleSize: 300, total: undefined }, ""],
  ])("%o reads %s", (input, words) => {
    expect(sampleShareTip(input)).toBe(words);
  });

  it("prices a topic's report against Topics where it is billed", () => {
    const pricing = {
      billed: true,
      per_1k: { topics: { fast: 2, thorough: 3.5 }, reports: 1000 },
    };
    expect(topicCostNote({ one: "session", pricing })).toBe(
      "Why it costs more than Topics: a report reads each session in depth with a larger model, about 1 credit each. Topics sorts every session with a small model, about 2 credits per 1,000.",
    );
    expect(topicCostNote({ one: "call", pricing, model: "thorough" })).toMatch(
      /each call .* with a short read, about 3\.5 credits per 1,000\.$/,
    );
    // Basic mode reads with no model, so it names no price.
    expect(topicCostNote({ one: "session", pricing, basic: true })).toMatch(
      /Topics sorts every session without a model\.$/,
    );
  });

  it("says it without numbers where nothing is billed", () => {
    expect(topicCostNote({ one: "session", pricing: { billed: false } })).toBe(
      "Why it costs more than Topics: a report reads each session in depth with a larger model. Topics sorts every session with a small model.",
    );
  });
});

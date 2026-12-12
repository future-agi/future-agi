import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { countWords } from "src/sections/insights-hub/why/whyApi";
import { answeredSplit } from "../../askFilter";
import SplitBars from "../SplitBars";
import { firstIsWorse, splitModel, splitTitle } from "../askSplit";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const CONFIG = "config-1";
const QUESTION = {
  configId: CONFIG,
  question: "Did the agent say the refund was done?",
  answerType: "yes_no",
  labels: ["Yes", "No"],
};
// A run of 1,000 traces, 620 Yes and 380 No: 300 Yes of 600 on the version,
// 320 of 400 on the rest. One failed row on each side.
const COUNTS = { [CONFIG]: { Yes: 620, No: 380, __error__: 2 } };
const SPLIT = {
  by: "prompt_version",
  value: "3f1c9a52-0000-4000-8000-000000000024",
  at: null,
  available: true,
  with: {
    n: 601,
    answers: { [CONFIG]: { Yes: 300, No: 300, __error__: 1 } },
  },
  without: {
    n: 401,
    answers: { [CONFIG]: { Yes: 320, No: 80, __error__: 1 } },
  },
};

const themeOf = (mode) => createTheme({ palette: palette(mode), typography });

function renderBars(props = {}, mode = "light") {
  return render(
    <ThemeProvider theme={themeOf(mode)}>
      <SplitBars
        split={SPLIT}
        question={QUESTION}
        by="prompt_version"
        label="Prompt v2.4"
        unit="traces"
        {...props}
      />
    </ThemeProvider>,
  );
}

describe("splitModel", () => {
  it("reads each side's share of Yes from the summary's split", () => {
    const model = splitModel(SPLIT, QUESTION);
    expect(model.state).toBe("bars");
    expect(model.answer).toBe("Yes");
    expect(model.with).toEqual({
      n: 601,
      answered: 600,
      count: 300,
      share: 0.5,
    });
    expect(model.without).toEqual({
      n: 401,
      answered: 400,
      count: 320,
      share: 0.8,
    });
  });

  it("averages, weighted by the answers on each side, to the headline", () => {
    const model = splitModel(SPLIT, QUESTION);
    const headline = answeredSplit(QUESTION, COUNTS[CONFIG]).labels.find(
      (entry) => entry.label === "Yes",
    ).share;
    const average =
      (model.with.share * model.with.answered +
        model.without.share * model.without.answered) /
      (model.with.answered + model.without.answered);
    expect(average).toBeCloseTo(headline, 10);
    expect(headline).toBeCloseTo(0.62, 10);
  });

  it("shows the most given answer of a category question", () => {
    const question = {
      configId: CONFIG,
      answerType: "category",
      labels: ["Refund", "Order"],
    };
    const model = splitModel(
      {
        ...SPLIT,
        with: { n: 10, answers: { [CONFIG]: { Refund: 2, Order: 8 } } },
        without: { n: 10, answers: { [CONFIG]: { Refund: 6, Order: 4 } } },
      },
      question,
    );
    expect(model.answer).toBe("Order");
    expect(model.with.share).toBeCloseTo(0.8);
    expect(model.without.share).toBeCloseTo(0.4);
  });

  it("says when the split can't be read, or has nothing on one side", () => {
    const unread = { ...SPLIT, available: false, with: null, without: null };
    expect(splitModel(unread, QUESTION)).toEqual({ state: "unavailable" });
    expect(
      splitModel({ ...SPLIT, with: { n: 0, answers: {} } }, QUESTION),
    ).toEqual({ state: "empty" });
  });

  it("is nothing without a split or before an answer lands", () => {
    expect(splitModel(null, QUESTION)).toBeNull();
    expect(splitModel(undefined, QUESTION)).toBeNull();
    expect(
      splitModel(
        {
          ...SPLIT,
          with: { n: 5, answers: {} },
          without: { n: 5, answers: {} },
        },
        QUESTION,
      ),
    ).toBeNull();
    // No rows on either side yet.
    expect(
      splitModel(
        {
          ...SPLIT,
          with: { n: 0, answers: {} },
          without: { n: 0, answers: {} },
        },
        QUESTION,
      ),
    ).toBeNull();
  });
});

describe("firstIsWorse", () => {
  const model = splitModel(SPLIT, QUESTION);

  it("needs the split to name the bad answer", () => {
    expect(firstIsWorse(model, undefined)).toBe(false);
  });

  it("is worse with more of the bad answer, or less Yes when No is bad", () => {
    // 50% Yes on the version against 80% on the rest.
    expect(firstIsWorse(model, "Yes")).toBe(false);
    expect(firstIsWorse(model, "No")).toBe(true);
  });
});

describe("SplitBars", () => {
  it.each(["light", "dark"])(
    "draws the version against the rest in %s mode",
    (mode) => {
      renderBars({}, mode);
      const card = screen.getByRole("region", {
        name: "Split by prompt version",
      });
      const rows = within(card).getAllByTestId("ask-split-row");
      expect(rows).toHaveLength(2);
      expect(rows[0]).toHaveTextContent("Prompt v2.4 traces");
      expect(rows[0]).toHaveTextContent("50% Yes");
      expect(rows[1]).toHaveTextContent("Other versions");
      expect(rows[1]).toHaveTextContent("80% Yes");
      const bars = within(card).getAllByTestId("ask-split-bar");
      expect(bars[0]).toHaveStyle({ width: "50%" });
      expect(bars[1]).toHaveStyle({ width: "80%" });
      // No good or bad colour without a bad answer.
      expect(rows[0]).not.toHaveAttribute("data-worse");
    },
  );

  it("turns the first bar red when it reads worse", () => {
    const theme = themeOf("light");
    renderBars({ bad: "No" });
    const row = screen.getAllByTestId("ask-split-row")[0];
    expect(row).toHaveAttribute("data-worse", "true");
    expect(within(row).getByTestId("ask-split-bar")).toHaveStyle({
      backgroundColor: theme.palette.status.danger.solid,
    });
  });

  it("keeps the first bar neutral when the rest reads worse", () => {
    renderBars({ bad: "Yes" });
    expect(screen.getAllByTestId("ask-split-row")[0]).not.toHaveAttribute(
      "data-worse",
    );
  });

  it("names a model split's sides", () => {
    renderBars({ by: "model", label: "claude-haiku-5-5" });
    const rows = screen.getAllByTestId("ask-split-row");
    expect(screen.getByText("Split by model")).toBeInTheDocument();
    expect(rows[0]).toHaveTextContent("claude-haiku-5-5 traces");
    expect(rows[1]).toHaveTextContent("Other models");
  });

  it("names a window split's sides by the day it starts", () => {
    renderBars({ by: "window", label: "Nov 24" });
    const rows = screen.getAllByTestId("ask-split-row");
    expect(screen.getByText("Split at Nov 24")).toBeInTheDocument();
    expect(rows[0]).toHaveTextContent("From Nov 24");
    expect(rows[1]).toHaveTextContent("Before Nov 24");
  });

  it("says the version split is unavailable while it can't be read", () => {
    renderBars({
      split: { ...SPLIT, available: false, with: null, without: null },
    });
    expect(screen.getByTestId("ask-split")).toHaveTextContent(
      "Split by prompt version unavailable",
    );
    expect(screen.queryAllByTestId("ask-split-row")).toHaveLength(0);
  });

  it("draws nothing without a split", () => {
    const { container } = renderBars({ split: undefined });
    expect(container).toBeEmptyDOMElement();
  });

  it("keeps the title within 6 words and each row to a name and a number", () => {
    const titles = [
      splitTitle("prompt_version", "Prompt v2.4"),
      splitTitle("model", "claude-haiku-5-5"),
      splitTitle("window", "Nov 24"),
    ];
    titles.forEach((title) =>
      expect(countWords(title)).toBeLessThanOrEqual(6),
    );
    renderBars();
    screen
      .getAllByTestId("ask-split-row")
      .forEach((row) =>
        expect(countWords(row.textContent)).toBeLessThanOrEqual(6),
      );
  });
});

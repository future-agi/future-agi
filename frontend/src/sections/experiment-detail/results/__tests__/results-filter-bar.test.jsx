// The results filter bar: one text input above the grid that takes the strict
// `filter=` expression of the results read, with the supported fields as
// help. Enter asks the read first; only an expression the read accepts is
// applied (the page puts it in the URL), so a refused one leaves the grid on
// its last good rows and shows the parser's message and position under the
// input. Clearing the input removes the filter.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import ResultsFilterBar, { filterSyntaxText } from "../ResultsFilterBar";

const h = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: h.get } };
});

const VIEW = {
  runIds: ["run-a", "run-b"],
  baselineId: "run-a",
  pills: [],
  show: "all",
  search: "",
  sort: "order",
};
const movement = {
  type: "movement",
  metric: "m-1",
  dir: "regressed",
  run: "run-b",
};
const typed = 'eq(status, "error")';

const accepted = () => ({
  data: {
    status: true,
    result: {
      total: 1,
      rows: [{ example_id: "row-1" }],
      pagination: { page: 0, has_more: false },
      scope: { complete: true },
      summary: { runs: [] },
    },
  },
});
const refused = (message) => ({
  status: false,
  type: "validation_error",
  code: "invalid",
  message: `filter: ${message}`,
  detail: `filter: ${message}`,
  attr: "filter",
  details: { filter: [message] },
  statusCode: 400,
});

function renderBar(props = {}) {
  const onApply = vi.fn();
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const utils = render(
    <QueryClientProvider client={client}>
      <ResultsFilterBar
        datasetId="dataset-1"
        view={VIEW}
        value=""
        onApply={onApply}
        {...props}
      />
    </QueryClientProvider>,
  );
  const rerender = (next) =>
    utils.rerender(
      <QueryClientProvider client={client}>
        <ResultsFilterBar
          datasetId="dataset-1"
          view={VIEW}
          value=""
          onApply={onApply}
          {...props}
          {...next}
        />
      </QueryClientProvider>,
    );
  return { onApply, rerender, client };
}

const input = () => screen.getByRole("textbox", { name: /filter/i });
const typeAndEnter = (text) => {
  fireEvent.change(input(), { target: { value: text } });
  fireEvent.keyDown(input(), { key: "Enter", code: "Enter" });
};
const sentFilters = () =>
  h.get.mock.calls.map(([, cfg]) => cfg?.params?.filter);

beforeEach(() => {
  h.get.mockReset();
});
afterEach(cleanup);

describe("results filter bar", () => {
  it("shows one input with plain-language help and the fields behind the info button", () => {
    renderBar();
    expect(input()).toBeTruthy();
    // Plain words, no expression syntax: the syntax is behind the info button.
    expect(input()).toHaveAttribute(
      "placeholder",
      "Filter rows by status, run or score",
    );
    expect(input().getAttribute("placeholder")).not.toMatch(/\(|<id>/);
    const help = screen.getByTestId("results-filter-help");
    expect(help.textContent).toBe(
      "Filter rows by status, run or evaluator score. Press Enter to apply.",
    );
    expect(help.textContent).not.toMatch(/run_id|vs_baseline|eval\./);
    expect(
      screen.getByRole("button", { name: "Filter syntax" }),
    ).toBeInTheDocument();
    const syntax = filterSyntaxText([]);
    for (const field of [
      "run_id",
      "status",
      "eval.<evaluator id>",
      "eval.<evaluator id>.passed",
      "vs_baseline.<evaluator id>",
    ]) {
      expect(syntax).toContain(field);
    }
  });

  it("asks the read with filter= on Enter and applies an accepted expression", async () => {
    h.get.mockResolvedValue(accepted());
    const { onApply } = renderBar();
    typeAndEnter(`  ${typed} `);
    await waitFor(() => expect(onApply).toHaveBeenCalledWith(typed));
    expect(sentFilters()).toContain(typed);
    expect(input()).not.toHaveAttribute("aria-invalid", "true");
  });

  it("does not ask the read while typing", () => {
    renderBar();
    fireEvent.change(input(), { target: { value: typed } });
    expect(h.get).not.toHaveBeenCalled();
  });

  it("shows the parser's message and position under the input and applies nothing", async () => {
    h.get.mockRejectedValue(
      refused("Expected ')' at position 18, found end of expression."),
    );
    const { onApply } = renderBar({ value: 'eq(status, "completed")' });
    typeAndEnter('eq(status, "error"');
    const error = await screen.findByTestId("results-filter-error");
    expect(error.textContent).toContain(
      "Expected ')' at position 18, found end of expression.",
    );
    expect(screen.getByTestId("results-filter-position").textContent).toMatch(
      /18/,
    );
    expect(input()).toHaveAttribute("aria-invalid", "true");
    expect(onApply).not.toHaveBeenCalled();
    // The typed text stays for the user to fix.
    expect(input()).toHaveValue('eq(status, "error"');
  });

  it("shows a refusal without a position as the message alone", async () => {
    h.get.mockRejectedValue(
      refused("Unknown field 'nonsense'. Supported fields: run_id."),
    );
    renderBar();
    typeAndEnter('eq(nonsense, "x")');
    const error = await screen.findByTestId("results-filter-error");
    expect(error.textContent).toContain("Unknown field 'nonsense'");
    expect(screen.queryByTestId("results-filter-position")).toBeNull();
  });

  it("asks the read with the typed expression alone while the movement filter is on", async () => {
    // ANDed in, a bare comma list would parse, then fail once the chips are
    // off or the link is opened without them.
    h.get.mockRejectedValue(
      refused("Expected end of expression at position 19, found ','."),
    );
    const { onApply } = renderBar({ view: { ...VIEW, pills: [movement] } });
    typeAndEnter('eq(status, "error"), eq(status, "ok")');
    await screen.findByTestId("results-filter-error");
    expect(sentFilters()[0]).toBe('eq(status, "error"), eq(status, "ok")');
    expect(screen.getByTestId("results-filter-error").textContent).toContain(
      "position 19",
    );
    expect(onApply).not.toHaveBeenCalled();
  });

  it("counts a link refusal's position in the typed text when the movement filter was ANDed in", () => {
    renderBar({
      view: { ...VIEW, pills: [movement] },
      value: 'eq(status, "error"',
      readError: refused("Expected ')' at position 22, found ','."),
    });
    expect(screen.getByTestId("results-filter-error").textContent).toContain(
      "position 18",
    );
  });

  it("drops an answer for text the user has since changed", async () => {
    let answer;
    h.get.mockImplementation(
      () => new Promise((resolve) => (answer = resolve)),
    );
    const { onApply } = renderBar();
    typeAndEnter(typed);
    await waitFor(() => expect(h.get).toHaveBeenCalled());
    fireEvent.change(input(), { target: { value: `${typed} x` } });
    answer(accepted());
    await new Promise((r) => setTimeout(r, 20));
    expect(onApply).not.toHaveBeenCalled();
    expect(input()).toHaveValue(`${typed} x`);
  });

  it("applies the expression when the read fails for another reason", async () => {
    h.get.mockRejectedValue({ message: "Server error", statusCode: 500 });
    const { onApply } = renderBar();
    typeAndEnter(typed);
    await waitFor(() => expect(onApply).toHaveBeenCalledWith(typed));
    expect(screen.queryByTestId("results-filter-error")).toBeNull();
  });

  it("removes the filter when the input is cleared, without a read", async () => {
    const { onApply } = renderBar({ value: typed });
    expect(input()).toHaveValue(typed);
    fireEvent.change(input(), { target: { value: "" } });
    expect(onApply).toHaveBeenCalledWith(null);
    expect(h.get).not.toHaveBeenCalled();
  });

  it("removes the filter with the clear button", () => {
    const { onApply } = renderBar({ value: typed });
    fireEvent.click(screen.getByRole("button", { name: /clear filter/i }));
    expect(onApply).toHaveBeenCalledWith(null);
    expect(input()).toHaveValue("");
  });

  it("follows the applied expression when the URL changes", () => {
    const { rerender } = renderBar({ value: typed });
    expect(input()).toHaveValue(typed);
    rerender({ value: 'eq(status, "completed")' });
    expect(input()).toHaveValue('eq(status, "completed")');
    rerender({ value: "" });
    expect(input()).toHaveValue("");
  });

  it("shows the read's refusal of the applied expression (a shared link)", () => {
    renderBar({
      value: 'eq(status, "error"',
      readError: refused(
        "Expected ')' at position 18, found end of expression.",
      ),
    });
    expect(screen.getByTestId("results-filter-error").textContent).toContain(
      "Expected ')' at position 18",
    );
    expect(input()).toHaveAttribute("aria-invalid", "true");
  });

  it("does not show a read error that is not about the expression", () => {
    renderBar({
      value: typed,
      readError: { message: "Server error", statusCode: 500 },
    });
    expect(screen.queryByTestId("results-filter-error")).toBeNull();
  });
});

describe("results filter bar: what the page will send", () => {
  const many = (n) =>
    `and(${Array.from({ length: n }, (_, i) => `eq(status, "s${i}")`).join(", ")})`;

  it("checks with one small page, not every page", async () => {
    h.get.mockResolvedValue(accepted());
    const { onApply } = renderBar();
    typeAndEnter(typed);
    await waitFor(() => expect(onApply).toHaveBeenCalledWith(typed));
    expect(h.get).toHaveBeenCalledTimes(1);
    expect(h.get.mock.calls[0][1].params.page_size).toBe(1);
  });

  it("refuses a typed expression that is too long once the movement filter is added", async () => {
    h.get.mockResolvedValue(accepted());
    const long = `eq(status, "${"x".repeat(4096 - 'eq(status, "")'.length)}")`;
    expect(long.length).toBe(4096);
    const { onApply } = renderBar({ view: { ...VIEW, pills: [movement] } });
    typeAndEnter(long);
    const error = await screen.findByTestId("results-filter-error");
    expect(error.textContent).toMatch(/4096/);
    expect(onApply).not.toHaveBeenCalled();
  });

  it("refuses a typed expression with too many conditions once the movement filter is added", async () => {
    h.get.mockResolvedValue(accepted());
    const { onApply } = renderBar({ view: { ...VIEW, pills: [movement] } });
    typeAndEnter(many(31));
    const error = await screen.findByTestId("results-filter-error");
    expect(error.textContent).toMatch(/at most 32 conditions/);
    expect(onApply).not.toHaveBeenCalled();
  });

  it("refuses a typed expression nested to the depth limit once the movement filter wraps it", async () => {
    h.get.mockResolvedValue(accepted());
    const deep = `${"and(".repeat(7)}eq(status, "error")${")".repeat(7)}`;
    const { onApply } = renderBar({ view: { ...VIEW, pills: [movement] } });
    typeAndEnter(deep);
    const error = await screen.findByTestId("results-filter-error");
    expect(error.textContent).toMatch(/depth of 8/);
    expect(onApply).not.toHaveBeenCalled();
  });

  it("applies the same depth-limit expression without a movement chip", async () => {
    h.get.mockResolvedValue(accepted());
    const deep = `${"and(".repeat(7)}eq(status, "error")${")".repeat(7)}`;
    const { onApply } = renderBar();
    typeAndEnter(deep);
    await waitFor(() => expect(onApply).toHaveBeenCalledWith(deep));
  });

  it("applies an expression one level under the depth limit with a movement chip", async () => {
    h.get.mockResolvedValue(accepted());
    const shallow = `${"and(".repeat(6)}eq(status, "error")${")".repeat(6)}`;
    const { onApply } = renderBar({ view: { ...VIEW, pills: [movement] } });
    typeAndEnter(shallow);
    await waitFor(() => expect(onApply).toHaveBeenCalledWith(shallow));
  });

  it("applies the same expression without a movement chip", async () => {
    h.get.mockResolvedValue(accepted());
    const { onApply } = renderBar();
    const text = many(31);
    typeAndEnter(text);
    await waitFor(() => expect(onApply).toHaveBeenCalledWith(text));
  });
});

describe("results filter bar: accessibility", () => {
  it("gives the input an id and links the error to it", async () => {
    h.get.mockRejectedValue(refused("Expected ')' at position 3, found ','."));
    renderBar();
    expect(input().id).toBeTruthy();
    typeAndEnter("eq(,");
    await screen.findByTestId("results-filter-error");
    const described = input().getAttribute("aria-describedby");
    expect(described).toBeTruthy();
    expect(document.getElementById(described).textContent).toMatch(
      /position 3/,
    );
  });

  it("keeps one live region mounted and only changes its text", async () => {
    h.get.mockRejectedValue(refused("Expected ')' at position 3, found ','."));
    renderBar();
    const region = document.querySelector("[aria-live]");
    expect(region).toBeTruthy();
    const politeness = region.getAttribute("aria-live");
    expect(document.querySelectorAll("[aria-live]").length).toBe(1);
    typeAndEnter("eq(,");
    await screen.findByTestId("results-filter-error");
    expect(document.querySelectorAll("[aria-live]").length).toBe(1);
    expect(document.querySelector("[aria-live]")).toBe(region);
    expect(region.getAttribute("aria-live")).toBe(politeness);
    expect(region.textContent).toMatch(/position 3/);
  });
});

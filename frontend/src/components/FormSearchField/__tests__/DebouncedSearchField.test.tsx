import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import DebouncedSearchField from "../DebouncedSearchField";

const box = () => screen.getByRole("textbox", { name: "Search rows" });
const type = (text: string) =>
  fireEvent.change(box(), { target: { value: text } });
const wait = (ms: number) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
const settle = () => wait(300);
const enter = (init = {}) =>
  act(async () => {
    fireEvent.keyDown(box(), { key: "Enter", ...init });
  });

// A screen that holds the search and can clear it.
function Screen({ onSearch }: { onSearch: (text: string) => void }) {
  const [query, setQuery] = useState("");
  return (
    <>
      <DebouncedSearchField
        label="Search rows"
        value={query}
        onSearch={(text) => {
          onSearch(text);
          setQuery(text);
        }}
        clearLabel="Clear search"
      />
      <output>{query}</output>
      <button type="button" onClick={() => setQuery("")}>
        Clear filters
      </button>
    </>
  );
}

describe("DebouncedSearchField", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("searches once, after typing settles", async () => {
    const onSearch = vi.fn();
    render(<DebouncedSearchField label="Search rows" onSearch={onSearch} />);
    type("r");
    await wait(200);
    type("re");
    await wait(200);
    type("ref");
    expect(box()).toHaveValue("ref");
    expect(onSearch).not.toHaveBeenCalled();
    await settle();
    expect(onSearch.mock.calls).toEqual([["ref"]]);
    expect(box()).toHaveValue("ref");
  });

  it("starts from the text it is given", () => {
    render(
      <DebouncedSearchField
        label="Search rows"
        placeholder="3 of 9 shown"
        initialText="refund"
        onSearch={vi.fn()}
      />,
    );
    expect(box()).toHaveValue("refund");
    expect(box()).toHaveAttribute("placeholder", "3 of 9 shown");
  });

  it("searches at once on Enter, and only once", async () => {
    const onSearch = vi.fn();
    render(<DebouncedSearchField label="Search rows" onSearch={onSearch} />);
    type("refund");
    await enter();
    expect(onSearch.mock.calls).toEqual([["refund"]]);
    await settle();
    expect(onSearch).toHaveBeenCalledTimes(1);
  });

  it("hands Enter on only when there is nothing left to search", async () => {
    const onEnter = vi.fn();
    render(
      <DebouncedSearchField
        label="Search rows"
        onSearch={vi.fn()}
        onEnter={(event) => onEnter(event.shiftKey)}
      />,
    );
    type("refund");
    await enter();
    expect(onEnter).not.toHaveBeenCalled();
    await enter({ shiftKey: true });
    expect(onEnter.mock.calls).toEqual([[true]]);
  });

  it("calls the newest onSearch when the screen changed while typing", async () => {
    const before = vi.fn();
    const after = vi.fn();
    const { rerender } = render(
      <DebouncedSearchField label="Search rows" onSearch={before} />,
    );
    type("refund");
    rerender(<DebouncedSearchField label="Search rows" onSearch={after} />);
    await settle();
    expect(before).not.toHaveBeenCalled();
    expect(after).toHaveBeenCalledWith("refund");
  });

  it("keeps what is being typed when the screen renders again with the old search", async () => {
    const onSearch = vi.fn();
    const field = (rows: number) => (
      <DebouncedSearchField
        label="Search rows"
        placeholder={`${rows} rows`}
        value="ref"
        onSearch={onSearch}
      />
    );
    const { rerender } = render(field(9));
    type("refund");
    rerender(field(3));
    expect(box()).toHaveValue("refund");
  });

  it("empties when the screen clears the search", async () => {
    render(<Screen onSearch={vi.fn()} />);
    type("refund");
    await settle();
    expect(screen.getByRole("status")).toHaveTextContent("refund");
    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(box()).toHaveValue("");
  });

  it("stays empty when the screen clears it before the typing settled", async () => {
    render(<Screen onSearch={vi.fn()} />);
    type("refund");
    await act(async () => {
      fireEvent.blur(box());
    });
    expect(screen.getByRole("status")).toHaveTextContent("refund");
    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    await settle();
    expect(box()).toHaveValue("");
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
  });

  it("drops a search still waiting when the screen changes it another way", async () => {
    const onSearch = vi.fn();
    const field = (value: string) => (
      <DebouncedSearchField
        label="Search rows"
        value={value}
        onSearch={onSearch}
      />
    );
    const { rerender } = render(field("ref"));
    type("refund");
    rerender(field(""));
    expect(box()).toHaveValue("");
    await settle();
    expect(onSearch).not.toHaveBeenCalled();
    expect(box()).toHaveValue("");
  });

  it("keeps typing when its own earlier search comes back late", async () => {
    const onSearch = vi.fn();
    const field = (value: string) => (
      <DebouncedSearchField
        label="Search rows"
        value={value}
        onSearch={onSearch}
      />
    );
    const { rerender } = render(field(""));
    type("ref");
    await settle();
    type("refund");
    rerender(field("ref"));
    expect(box()).toHaveValue("refund");
    await settle();
    expect(onSearch.mock.calls).toEqual([["ref"], ["refund"]]);
  });

  it("waits out the delay on blur when the screen doesn't hold the search", async () => {
    const onSearch = vi.fn();
    render(<DebouncedSearchField label="Search rows" onSearch={onSearch} />);
    type("refund");
    await act(async () => {
      fireEvent.blur(box());
    });
    expect(onSearch).not.toHaveBeenCalled();
    await settle();
    expect(onSearch).toHaveBeenCalledWith("refund");
  });

  it("clears at once from its own button and gives the box focus back", async () => {
    const onSearch = vi.fn();
    render(<Screen onSearch={onSearch} />);
    expect(screen.queryByRole("button", { name: "Clear search" })).toBeNull();
    type("refund");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Clear search" }));
    });
    expect(box()).toHaveValue("");
    expect(box()).toHaveFocus();
    await settle();
    expect(onSearch.mock.calls).toEqual([[""]]);
    expect(screen.queryByRole("button", { name: "Clear search" })).toBeNull();
  });
});

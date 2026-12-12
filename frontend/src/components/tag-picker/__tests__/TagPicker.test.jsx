import { afterEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import TagPicker from "../TagPicker";

const chipLabels = (container) =>
  Array.from(container.querySelectorAll(".MuiChip-label")).map(
    (el) => el.textContent,
  );

const renderListCell = (props = {}) =>
  render(
    <TagPicker
      tags={["checkout-flow-regression", "beta", "prod"]}
      onChange={vi.fn()}
      variant="list"
      projectName="Shop"
      {...props}
    />,
  );

// Captures the observer the list cell creates, so a test can report widths.
const stubResizeObserver = () => {
  const observer = { callback: null, disconnect: vi.fn() };
  vi.stubGlobal(
    "ResizeObserver",
    class {
      constructor(callback) {
        observer.callback = callback;
      }

      observe() {}

      unobserve() {}

      disconnect() {
        observer.disconnect();
      }
    },
  );
  observer.report = (width) =>
    act(() => observer.callback([{ contentRect: { width } }]));
  return observer;
};

const typeNewTag = async (text) => {
  await userEvent.click(screen.getByRole("button", { name: "Edit tags" }));
  await userEvent.click(
    screen.getByPlaceholderText("Type new tag and press Enter"),
  );
  await userEvent.paste(text);
  await userEvent.keyboard("{Enter}");
};

describe("TagPicker", () => {
  it("refuses a new tag over maxTagLength and says why", async () => {
    const onChange = vi.fn();
    render(<TagPicker tags={[]} onChange={onChange} maxTagLength={4} />);
    await typeNewTag("abcde");
    expect(
      screen.getByText("A tag can be at most 4 characters"),
    ).toBeInTheDocument();
    expect(onChange).not.toHaveBeenCalled();
  });

  it("adds a tag at the limit", async () => {
    const onChange = vi.fn();
    render(<TagPicker tags={[]} onChange={onChange} maxTagLength={4} />);
    await typeNewTag("abcd");
    expect(onChange).toHaveBeenCalledWith(["abcd"]);
  });

  it("puts no limit on a picker that does not ask for one", async () => {
    const onChange = vi.fn();
    render(<TagPicker tags={[]} onChange={onChange} />);
    await typeNewTag("x".repeat(100));
    expect(onChange).toHaveBeenCalledWith(["x".repeat(100)]);
  });

  // A guard on behaviour the picker already had, kept while it is reworked.
  it("still trims a new tag on Enter and ignores blanks and duplicates", async () => {
    const onChange = vi.fn();
    render(<TagPicker tags={["prod"]} onChange={onChange} />);
    await userEvent.click(screen.getByRole("button", { name: "Edit tags" }));
    const input = screen.getByPlaceholderText("Type new tag and press Enter");

    await userEvent.type(input, "  beta  {Enter}");
    expect(onChange).toHaveBeenCalledWith(["prod", "beta"]);
    expect(input).toHaveValue("");

    await userEvent.type(input, "   {Enter}");
    await userEvent.clear(input);
    await userEvent.type(input, " prod {Enter}");
    expect(onChange).toHaveBeenCalledTimes(1);
  });
});

describe("TagPicker default (picker) variant", () => {
  it("shows two chips and +N-2, and opens straight into the editor", async () => {
    const onOpen = vi.fn();
    const { container } = render(
      <TagPicker
        tags={["a", "b", "c", "d"]}
        onChange={vi.fn()}
        onOpen={onOpen}
      />,
    );
    expect(chipLabels(container)).toEqual(["a", "b"]);
    expect(container).toHaveTextContent("+2");
    const trigger = screen.getByRole("button", { name: "Edit tags" });
    expect(trigger).toHaveAttribute("aria-haspopup", "dialog");
    expect(trigger).toHaveAttribute("aria-expanded", "false");

    await userEvent.click(trigger);
    expect(screen.getByRole("dialog", { name: "Tags" })).toBeInTheDocument();
    expect(screen.getByPlaceholderText("Search tags")).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "c" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Close" })).toBeNull();
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    expect(onOpen).toHaveBeenCalledTimes(1);
  });

  it("names the project and count when given a project name", () => {
    render(<TagPicker tags={["a"]} onChange={vi.fn()} projectName="Shop" />);
    expect(
      screen.getByRole("button", { name: "Edit tags for project Shop, 1 tag" }),
    ).toBeInTheDocument();
  });

  it("keeps a disabled trigger out of the tab order and unopened", async () => {
    render(
      <TagPicker tags={["a"]} onChange={vi.fn()} disabled disabledReason="x" />,
    );
    const trigger = screen.getByRole("button", { name: "Edit tags" });
    expect(trigger).toHaveAttribute("tabindex", "-1");
    expect(trigger).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(trigger);
    // Space does not scroll the page from a trigger, even a disabled one.
    expect(fireEvent.keyDown(trigger, { key: " " })).toBe(false);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("pauses edits after a failed refresh but keeps the controls focusable", async () => {
    const onChange = vi.fn();
    const onRetryTags = vi.fn();
    render(
      <TagPicker
        tags={["a"]}
        knownTags={["b"]}
        onChange={onChange}
        status="stale"
        onRetryTags={onRetryTags}
      />,
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Edit tags (couldn't refresh)" }),
    );

    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(
      "Couldn't refresh tags. Showing the last known tags.",
    );
    await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(onRetryTags).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("status")).toHaveTextContent(
      "Couldn't refresh tags. Editing paused.",
    );

    const row = screen.getByRole("checkbox", { name: "b" }).closest(
      '[role="button"]',
    );
    expect(row).toHaveAttribute("aria-disabled", "true");
    expect(row).toHaveAttribute("tabindex", "0");
    await userEvent.click(row);
    const input = screen.getByPlaceholderText("Type new tag and press Enter");
    expect(input).toHaveAttribute("readonly");
    await userEvent.type(input, "c{Enter}");
    expect(onChange).not.toHaveBeenCalled();
  });
});

describe("TagPicker list variant", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("shows one preview chip and the exact count of the rest", () => {
    const { container } = renderListCell();
    expect(chipLabels(container)).toEqual(["checkout-flow-regression"]);
    expect(container).toHaveTextContent("+2");
    expect(
      screen.getByRole("button", {
        name: "View tags for project Shop, 3 tags",
      }),
    ).toHaveAttribute("aria-haspopup", "dialog");
  });

  it("shows no +K for a single tag", () => {
    const { container } = renderListCell({ tags: ["prod"] });
    expect(chipLabels(container)).toEqual(["prod"]);
    expect(container).not.toHaveTextContent("+");
    expect(
      screen.getByRole("button", { name: "View tags for project Shop, 1 tag" }),
    ).toBeInTheDocument();
  });

  it("falls back to a count when the cell is narrow", () => {
    const observer = stubResizeObserver();
    const { container, rerender, unmount } = renderListCell();

    observer.report(60);
    expect(chipLabels(container)).toEqual([]);
    expect(container).toHaveTextContent("3 tags");

    rerender(<TagPicker tags={["prod"]} onChange={vi.fn()} variant="list" />);
    expect(container).toHaveTextContent("1 tag");

    observer.report(120);
    expect(chipLabels(container)).toEqual(["prod"]);

    unmount();
    expect(observer.disconnect).toHaveBeenCalled();
  });

  it("still renders the chip where ResizeObserver does not exist", () => {
    vi.stubGlobal("ResizeObserver", undefined);
    const { container } = renderListCell();
    expect(chipLabels(container)).toEqual(["checkout-flow-regression"]);
  });

  it("says No tags, Loading, Tags unavailable, or that a refresh failed", () => {
    const { container, rerender } = renderListCell({ tags: [] });
    expect(container).toHaveTextContent("No tags");

    const cell = (props) => (
      <TagPicker
        tags={["prod"]}
        onChange={vi.fn()}
        variant="list"
        projectName="Shop"
        {...props}
      />
    );
    rerender(cell({ tags: [], status: "loading" }));
    expect(container).toHaveTextContent("Loading");
    expect(
      screen.getByRole("button", {
        name: "View tags for project Shop, loading",
      }),
    ).toBeInTheDocument();

    rerender(cell({ tags: [], status: "unavailable" }));
    expect(container).toHaveTextContent("Tags unavailable");

    rerender(cell({ status: "stale" }));
    expect(chipLabels(container)).toEqual(["prod"]);
    expect(screen.getByTitle("Couldn't refresh tags")).toBeInTheDocument();
    expect(
      screen.getByRole("button", {
        name: "View tags for project Shop, 1 tag (couldn't refresh)",
      }),
    ).toBeInTheDocument();
  });

  it("opens read-only first and edits only after Edit tags", async () => {
    const onOpen = vi.fn();
    const onChange = vi.fn();
    renderListCell({ onOpen, onChange, knownTags: ["staging"] });
    await userEvent.click(
      screen.getByRole("button", {
        name: "View tags for project Shop, 3 tags",
      }),
    );

    const dialog = screen.getByRole("dialog", { name: "Tags (3)" });
    expect(
      within(dialog).getByText("checkout-flow-regression"),
    ).toBeInTheDocument();
    expect(screen.queryByPlaceholderText("Search tags")).toBeNull();
    expect(onOpen).not.toHaveBeenCalled();

    await userEvent.click(screen.getByRole("button", { name: "Edit tags" }));
    expect(onOpen).toHaveBeenCalledTimes(1);
    expect(screen.getByPlaceholderText("Search tags")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("checkbox", { name: "staging" }));
    expect(onChange).toHaveBeenCalledWith([
      "checkout-flow-regression",
      "beta",
      "prod",
      "staging",
    ]);

    await userEvent.click(screen.getByRole("button", { name: "Back to tags" }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Edit tags" })).toHaveFocus(),
    );

    await userEvent.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("sends focus to Close on Back to tags once editing is paused", async () => {
    const onChange = vi.fn();
    const { rerender } = renderListCell({ onChange, knownTags: ["staging"] });
    await userEvent.click(
      screen.getByRole("button", {
        name: "View tags for project Shop, 3 tags",
      }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Edit tags" }));

    rerender(
      <TagPicker
        tags={["checkout-flow-regression", "beta", "prod"]}
        knownTags={["staging"]}
        onChange={onChange}
        variant="list"
        projectName="Shop"
        status="stale"
      />,
    );
    await userEvent.click(screen.getByRole("checkbox", { name: "staging" }));
    expect(onChange).not.toHaveBeenCalled();

    await userEvent.click(screen.getByRole("button", { name: "Back to tags" }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Close" })).toHaveFocus(),
    );
  });

  it("offers Add tags when the project has none", async () => {
    renderListCell({ tags: [] });
    await userEvent.click(
      screen.getByRole("button", {
        name: "View tags for project Shop, 0 tags",
      }),
    );
    expect(
      screen.getByRole("dialog", { name: "Tags (0)" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Add tags" }),
    ).toBeInTheDocument();
  });

  it("explains unavailable tags with a Retry and keeps editing paused", async () => {
    const onOpen = vi.fn();
    const onRetryTags = vi.fn();
    renderListCell({
      tags: [],
      status: "unavailable",
      onOpen,
      onRetryTags,
      tagsFetching: true,
    });
    await userEvent.click(
      screen.getByRole("button", {
        name: "View tags for project Shop, tags unavailable",
      }),
    );

    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("Tags unavailable.");
    expect(within(alert).getByRole("button", { name: "Retry" })).toBeDisabled();
    const add = screen.getByRole("button", { name: "Add tags" });
    expect(add).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(add);
    expect(onOpen).not.toHaveBeenCalled();
    expect(screen.queryByPlaceholderText("Search tags")).toBeNull();
  });
});

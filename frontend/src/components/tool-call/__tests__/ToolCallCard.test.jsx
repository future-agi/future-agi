import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";

import DefaultToolCallCard, {
  ToolCallCard,
  ToolResultCard,
} from "../ToolCallCard";

// Icons are decorative here; keep them out of the accessible names.
vi.mock("src/components/iconify", () => ({ default: () => null }));

const TOOL = "lookup_order";

// Renders one tool call and returns its header (the role="button" element).
const renderCall = (args = "{}", extraProps = {}) => {
  render(
    <ToolCallCard toolCall={{ name: TOOL, arguments: args }} {...extraProps} />,
  );
  return screen.getByRole("button", { name: extraProps.label || TOOL });
};

// Renders one tool result and returns its header.
const renderResult = (content, extraProps = {}) => {
  render(<ToolResultCard content={content} {...extraProps} />);
  return screen.getByRole("button", {
    name: extraProps.label || "Tool result",
  });
};

// The body sits in a Collapse, which keeps it mounted while closed. useId ids
// contain colons, so look the body up by id rather than with a CSS selector.
const bodyOf = (header) =>
  document.getElementById(header.getAttribute("aria-controls"));

const preOf = (header) => bodyOf(header).querySelector("pre");

describe("ToolCallCard", () => {
  it("keeps the default export as ToolCallCard", () => {
    expect(DefaultToolCallCard).toBe(ToolCallCard);
  });

  it("is a collapsed button named by the tool, and a click toggles it", () => {
    const header = renderCall();
    expect(header).toHaveAttribute("aria-expanded", "false");
    expect(header).toHaveAttribute("tabindex", "0");

    fireEvent.click(header);
    expect(header).toHaveAttribute("aria-expanded", "true");

    fireEvent.click(header);
    expect(header).toHaveAttribute("aria-expanded", "false");
  });

  it("toggles on Enter and Space and prevents their default action", () => {
    const header = renderCall();

    // fireEvent returns false when the handler called preventDefault.
    expect(fireEvent.keyDown(header, { key: "Enter" })).toBe(false);
    expect(header).toHaveAttribute("aria-expanded", "true");

    expect(fireEvent.keyDown(header, { key: " " })).toBe(false);
    expect(header).toHaveAttribute("aria-expanded", "false");
  });

  it("ignores other keys", () => {
    const header = renderCall();

    expect(fireEvent.keyDown(header, { key: "a" })).toBe(true);
    expect(header).toHaveAttribute("aria-expanded", "false");
  });

  it("points aria-controls at the body", () => {
    const header = renderCall();
    const controls = header.getAttribute("aria-controls");
    expect(controls).toBeTruthy();

    const body = bodyOf(header);
    expect(body).not.toBeNull();
    expect(body.id).toBe(controls);
    expect(body.querySelector("pre")).not.toBeNull();
  });

  it("pretty-prints object arguments as JSON", () => {
    const header = renderCall({ a: 1 });
    // textContent, not toHaveTextContent: the latter collapses whitespace.
    expect(preOf(header).textContent).toBe(JSON.stringify({ a: 1 }, null, 2));
  });

  it("shows string arguments unchanged", () => {
    const args = '{"order_id":"o-1"}';
    const header = renderCall(args);
    expect(preOf(header).textContent).toBe(args);
  });

  it("supports opt-in defaultOpen and custom label", () => {
    const header = renderCall(
      { order_id: "o-1" },
      { label: "Arguments", defaultOpen: true },
    );
    expect(header).toHaveAttribute("aria-expanded", "true");
    expect(preOf(header).textContent).toBe(
      JSON.stringify({ order_id: "o-1" }, null, 2),
    );
  });
});

describe("ToolResultCard", () => {
  it("is a collapsed button labelled Tool result that toggles", () => {
    const header = renderResult("order shipped");
    expect(header).toHaveAttribute("aria-expanded", "false");

    fireEvent.click(header);
    expect(header).toHaveAttribute("aria-expanded", "true");
  });

  it("shows string content unchanged", () => {
    const content = "line one\n  line two";
    const header = renderResult(content);
    expect(preOf(header).textContent).toBe(content);
  });

  it("pretty-prints object content as JSON", () => {
    const content = { status: "shipped", items: [1, 2] };
    const header = renderResult(content);
    expect(preOf(header).textContent).toBe(JSON.stringify(content, null, 2));
  });

  it("supports opt-in defaultOpen and custom label", () => {
    const header = renderResult("ok", { label: "Output", defaultOpen: true });
    expect(header).toHaveAttribute("aria-expanded", "true");
    expect(preOf(header).textContent).toBe("ok");
  });
});

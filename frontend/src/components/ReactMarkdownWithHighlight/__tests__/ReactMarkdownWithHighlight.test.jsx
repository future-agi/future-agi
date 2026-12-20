import { describe, it, expect, vi } from "vitest";
import { render } from "src/utils/test-utils";
import ReactMarkdown from "react-markdown";

import {
  safeMarkdownComponents,
  safeUrlTransform,
} from "src/utils/safe-markdown";
import MarkdownWithVariableHighlight from "../ReactMarkdownWithHighlight";

// Pass-through spy: the real react-markdown renders, and the last call's
// props show which settings the component used.
vi.mock("react-markdown", async (importOriginal) => {
  const actual = await importOriginal();
  return { default: vi.fn(actual.default) };
});

// Nothing from another host may load on render: no <img> and no CSS url().
const expectNothingLoaded = (container) => {
  expect(container.querySelector("img")).toBeNull();
  const styles = Array.from(container.querySelectorAll("[style]")).map((el) =>
    el.getAttribute("style"),
  );
  styles.forEach((style) => expect(style).not.toMatch(/url\s*\(/i));
};

describe("MarkdownWithVariableHighlight", () => {
  it("does not load a raw HTML image from another host", () => {
    const content = 'before <img src="https://other.example/a.png"> after';
    const { container } = render(
      <MarkdownWithVariableHighlight content={content} />,
    );
    expectNothingLoaded(container);
  });

  it("does not load a markdown image from another host", () => {
    const content = "![chart](https://other.example/c.png)";
    const { container } = render(
      <MarkdownWithVariableHighlight content={content} />,
    );
    expectNothingLoaded(container);
  });

  it("drops a span style that loads a URL", () => {
    const content =
      '<span style="background:url(https://other.example/b)">note</span>';
    const { container } = render(
      <MarkdownWithVariableHighlight content={content} />,
    );
    expectNothingLoaded(container);
    expect(container).toHaveTextContent("note");
  });

  it("keeps the variable highlight color", () => {
    const { container } = render(
      <MarkdownWithVariableHighlight
        content="Hello {{name}}"
        variables={["name"]}
      />,
    );
    const highlight = Array.from(container.querySelectorAll("span")).find(
      (span) => span.textContent === "{{name}}",
    );
    expect(highlight).toBeTruthy();
    expect(highlight.style.color).not.toBe("");
  });

  it("renders through the shared safe markdown settings", () => {
    render(<MarkdownWithVariableHighlight content="text" />);
    const props = ReactMarkdown.mock.lastCall[0];
    expect(props.urlTransform).toBe(safeUrlTransform);
    expect(props.components.a).toBe(safeMarkdownComponents.a);
    expect(props.components.img).toBe(safeMarkdownComponents.img);
    expect(props.components.span).toBe(safeMarkdownComponents.span);
  });
});

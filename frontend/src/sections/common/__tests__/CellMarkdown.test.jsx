import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen } from "src/utils/test-utils";

import CellMarkdown from "../CellMarkdown";

describe("CellMarkdown images, links and inline styles", () => {
  it("shows a markdown image from another origin as a link", () => {
    const { container } = render(
      <CellMarkdown text="Result ![x](https://evil.example/?q=secret)" />,
    );

    expect(container.querySelector("img")).toBeNull();
    const link = screen.getByRole("link", { name: "x" });
    expect(link).toHaveAttribute("href", "https://evil.example/?q=secret");
    expect(link).toHaveAttribute("rel", "noopener noreferrer nofollow");
  });

  it("shows an HTML image from another origin as a link", () => {
    const { container } = render(
      <CellMarkdown text='Result <img src="https://evil.example/a.png?q=secret" alt="chart">' />,
    );

    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByRole("link", { name: "chart" })).toHaveAttribute(
      "href",
      "https://evil.example/a.png?q=secret",
    );
  });

  it("still renders a same-origin image", () => {
    const src = `${window.location.origin}/static/chart.png`;
    const { container } = render(<CellMarkdown text={`![chart](${src})`} />);

    const image = container.querySelector("img");
    expect(image).not.toBeNull();
    expect(image).toHaveAttribute("src", src);
  });

  it("drops picture sources and keeps the checked image", () => {
    const { container } = render(
      <CellMarkdown text='<picture><source srcset="https://evil.example/b.png"><img src="/static/ok.png" alt="ok"></picture>' />,
    );

    expect(container.querySelector("source")).toBeNull();
    expect(container.querySelector("[srcset]")).toBeNull();
    expect(container.querySelector("img")).toHaveAttribute(
      "src",
      "/static/ok.png",
    );
  });

  it("keeps text colours on spans but drops style values with url()", () => {
    render(
      <CellMarkdown text='<span style="background:url(https://evil.example/c.png);color:red">note</span>' />,
    );

    const span = screen.getByText("note");
    expect(span.getAttribute("style") || "").not.toMatch(/url/i);
    // jsdom reports computed colours as rgb().
    expect(span).toHaveStyle({ color: "rgb(255, 0, 0)" });
  });

  it("keeps the highlight span styles callers pass in", () => {
    render(
      <CellMarkdown text='Found <span style="background-color: yellow; font-weight: 600;">match</span> here' />,
    );

    expect(screen.getByText("match")).toHaveStyle({
      backgroundColor: "rgb(255, 255, 0)",
      fontWeight: "600",
    });
  });

  it("renders a link with an unsupported scheme as plain text", () => {
    const { container } = render(
      <CellMarkdown text="Open [this](javascript:alert(1)) now" />,
    );

    expect(container.querySelector("a")).toBeNull();
    expect(screen.getByText("this")).toBeInTheDocument();
  });
});

const CODE_REPLY =
  "```python\ndef add(a, b):\n    # sum two numbers\n    return a + b\n```";

describe("CellMarkdown preserveText", () => {
  it("keeps a fenced code block with its indentation and comments", () => {
    const { container } = render(
      <CellMarkdown preserveText text={CODE_REPLY} />,
    );

    const code = container.querySelector("pre code");
    expect(code).not.toBeNull();
    expect(code.textContent).toContain("    # sum two numbers");
    expect(code.textContent).toContain("    return a + b");
    expect(container.querySelector("h1")).toBeNull();
  });

  it("does not turn ' - ' in prose into a list", () => {
    const { container } = render(
      <CellMarkdown preserveText text="Is 10 - 3 = 7?" />,
    );

    expect(container.querySelector("li")).toBeNull();
    expect(container.querySelector("p")).toHaveTextContent("Is 10 - 3 = 7?");
  });

  it("keeps a comparison as written", () => {
    const { container } = render(
      <CellMarkdown preserveText text="x < 5 and y > 2" />,
    );

    expect(container.querySelector("p")).toHaveTextContent("x < 5 and y > 2");
  });

  it("still sanitises raw HTML", () => {
    const { container } = render(
      <CellMarkdown
        preserveText
        text='<img src="https://evil.example/x.png" alt="x">'
      />,
    );

    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByRole("link", { name: "x" })).toBeInTheDocument();
  });

  it("leaves the default rewrite in place for other callers", () => {
    const { container } = render(<CellMarkdown text="a - b - c" />);

    expect(container.querySelectorAll("li").length).toBeGreaterThan(0);
  });
});

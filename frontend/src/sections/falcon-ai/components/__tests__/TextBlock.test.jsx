import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen } from "src/utils/test-utils";

import TextBlock from "../TextBlock";

describe("TextBlock markdown images and links", () => {
  it("shows an image from another origin as a link instead of loading it", () => {
    const { container } = render(
      <TextBlock content="Summary ![x](https://evil.example/?q=secret) done" />,
    );

    expect(container.querySelector("img")).toBeNull();
    const link = screen.getByRole("link", { name: "x" });
    expect(link).toHaveAttribute("href", "https://evil.example/?q=secret");
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer nofollow");
  });

  it("still renders an image served from the app's own origin", () => {
    const src = `${window.location.origin}/static/chart.png`;
    const { container } = render(
      <TextBlock content={`![chart](${src}) and ![logo](/static/logo.png)`} />,
    );

    const images = container.querySelectorAll("img");
    expect(images).toHaveLength(2);
    expect(images[0]).toHaveAttribute("src", src);
    expect(images[0]).toHaveAttribute("alt", "chart");
    expect(images[1]).toHaveAttribute("src", "/static/logo.png");
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("renders a link with an unsupported scheme as plain text", () => {
    const { container } = render(
      <TextBlock content="Click [run it](javascript:alert(1)) now" />,
    );

    expect(screen.queryByRole("link")).toBeNull();
    expect(container.querySelector("a")).toBeNull();
    expect(screen.getByText("run it")).toBeInTheDocument();
  });

  it("keeps http links clickable with rel nofollow", () => {
    render(<TextBlock content="See [docs](https://docs.example/guide)" />);

    const link = screen.getByRole("link", { name: "docs" });
    expect(link).toHaveAttribute("href", "https://docs.example/guide");
    expect(link).toHaveAttribute("rel", "noopener noreferrer nofollow");
  });
});

import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen } from "src/utils/test-utils";

import SafeMarkdown, {
  isAllowedImageSrc,
  isAllowedLinkHref,
  safeInlineStyle,
  safeUrlTransform,
} from "../safe-markdown";

// Built at runtime so no source literal starts with the scheme.
const SCRIPT_URL = ["javascript", "alert(1)"].join(":");

describe("isAllowedImageSrc", () => {
  it("allows relative and same-origin URLs", () => {
    expect(isAllowedImageSrc("/static/a.png")).toBe(true);
    expect(isAllowedImageSrc("static/a.png")).toBe(true);
    expect(isAllowedImageSrc(`${window.location.origin}/a.png`)).toBe(true);
  });

  it("allows raster data URLs only", () => {
    expect(isAllowedImageSrc("data:image/png;base64,iVBORw0KGgo=")).toBe(true);
    expect(isAllowedImageSrc("data:image/jpeg;base64,/9j/4AAQ")).toBe(true);
    expect(isAllowedImageSrc("data:image/gif;base64,R0lGOD")).toBe(true);
    expect(isAllowedImageSrc("data:image/webp;base64,UklGR")).toBe(true);
    expect(isAllowedImageSrc("data:image/svg+xml;base64,PHN2Zz4=")).toBe(false);
    expect(isAllowedImageSrc("data:text/html,<b>x</b>")).toBe(false);
  });

  it("rejects other origins, empty values and other schemes", () => {
    expect(isAllowedImageSrc("https://evil.example/a.png")).toBe(false);
    expect(isAllowedImageSrc("//evil.example/a.png")).toBe(false);
    expect(isAllowedImageSrc("/\\evil.example/a.png")).toBe(false);
    expect(isAllowedImageSrc("")).toBe(false);
    expect(isAllowedImageSrc("   ")).toBe(false);
    expect(isAllowedImageSrc(undefined)).toBe(false);
    expect(isAllowedImageSrc(SCRIPT_URL)).toBe(false);
  });
});

describe("isAllowedLinkHref", () => {
  it("allows http, https, mailto and relative links", () => {
    expect(isAllowedLinkHref("https://docs.example/a")).toBe(true);
    expect(isAllowedLinkHref("http://docs.example/a")).toBe(true);
    expect(isAllowedLinkHref("mailto:team@example.com")).toBe(true);
    expect(isAllowedLinkHref("/dashboard")).toBe(true);
    expect(isAllowedLinkHref("#section")).toBe(true);
  });

  it("rejects empty values and other schemes", () => {
    expect(isAllowedLinkHref("")).toBe(false);
    expect(isAllowedLinkHref(undefined)).toBe(false);
    expect(isAllowedLinkHref(SCRIPT_URL)).toBe(false);
    expect(isAllowedLinkHref("data:text/html,<b>x</b>")).toBe(false);
    expect(isAllowedLinkHref("vbscript:x")).toBe(false);
  });
});

describe("safeUrlTransform", () => {
  it("keeps relative, http(s) and mailto URLs", () => {
    expect(safeUrlTransform("/a", "href", { tagName: "a" })).toBe("/a");
    expect(
      safeUrlTransform("https://x.example", "href", { tagName: "a" }),
    ).toBe("https://x.example");
    expect(safeUrlTransform("mailto:a@example.com", "href", {})).toBe(
      "mailto:a@example.com",
    );
  });

  it("keeps raster data URLs only on img src", () => {
    const png = "data:image/png;base64,iVBORw0KGgo=";
    expect(safeUrlTransform(png, "src", { tagName: "img" })).toBe(png);
    expect(safeUrlTransform(png, "href", { tagName: "a" })).toBe("");
  });

  it("clears other schemes", () => {
    expect(safeUrlTransform(SCRIPT_URL, "href", { tagName: "a" })).toBe("");
    expect(
      safeUrlTransform("data:image/svg+xml;base64,PHN2Zz4=", "src", {
        tagName: "img",
      }),
    ).toBe("");
  });
});

describe("safeInlineStyle", () => {
  it("keeps text properties and drops the rest", () => {
    expect(
      safeInlineStyle({
        color: "red",
        backgroundColor: "yellow",
        backgroundImage: "url(https://evil.example/a.png)",
        background: "url(https://evil.example/b.png)",
      }),
    ).toEqual({ color: "red", backgroundColor: "yellow" });
  });

  it("parses a CSS string", () => {
    expect(
      safeInlineStyle("Color: red; font-weight: bold; list-style: url(x)"),
    ).toEqual({ color: "red", fontWeight: "bold" });
  });

  it("drops url() even on an allowed property", () => {
    expect(safeInlineStyle({ color: "url(https://evil.example/a)" })).toBe(
      undefined,
    );
  });
});

describe("SafeMarkdown", () => {
  it("keeps its own link and image handling over caller components", () => {
    const { container } = render(
      <SafeMarkdown
        components={{
          a: () => <b>caller link</b>,
          img: () => <i>caller image</i>,
        }}
      >
        {"[docs](https://docs.example) ![x](https://evil.example/?q=secret)"}
      </SafeMarkdown>,
    );

    expect(screen.queryByText("caller link")).toBeNull();
    expect(screen.queryByText("caller image")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByRole("link", { name: "docs" })).toHaveAttribute(
      "rel",
      "noopener noreferrer nofollow",
    );
    expect(screen.getByRole("link", { name: "x" })).toHaveAttribute(
      "href",
      "https://evil.example/?q=secret",
    );
  });

  it("renders a raster data image", () => {
    const { container } = render(
      <SafeMarkdown>
        {"![dot](data:image/png;base64,iVBORw0KGgo=)"}
      </SafeMarkdown>,
    );

    expect(container.querySelector("img")).toHaveAttribute(
      "src",
      "data:image/png;base64,iVBORw0KGgo=",
    );
  });

  it("does not render an svg data image or a link for it", () => {
    const { container } = render(
      <SafeMarkdown>
        {"![shape](data:image/svg+xml;base64,PHN2Zz4=)"}
      </SafeMarkdown>,
    );

    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("a")).toBeNull();
    expect(screen.getByText("shape")).toBeInTheDocument();
  });

  it("shows a blocked image inside a link as text so the link keeps the click", () => {
    const { container } = render(
      <SafeMarkdown>
        {"[![b](https://other.example/x.svg)](https://site.example)"}
      </SafeMarkdown>,
    );

    const anchors = container.querySelectorAll("a");
    expect(anchors).toHaveLength(1);
    expect(anchors[0].href).toBe("https://site.example/");
    expect(anchors[0]).toHaveTextContent("b");
    expect(container.querySelector("img")).toBeNull();
  });

  it("shows the URL as text for a blocked image without alt inside a link", () => {
    const { container } = render(
      <SafeMarkdown>
        {"[![](https://other.example/x.svg)](https://site.example)"}
      </SafeMarkdown>,
    );

    const anchors = container.querySelectorAll("a");
    expect(anchors).toHaveLength(1);
    expect(anchors[0].href).toBe("https://site.example/");
    expect(anchors[0]).toHaveTextContent("https://other.example/x.svg");
    expect(container.querySelector("img")).toBeNull();
  });

  it("still renders an allowed image inside a link", () => {
    const { container } = render(
      <SafeMarkdown>
        {"[![dot](data:image/png;base64,iVBORw0KGgo=)](https://site.example)"}
      </SafeMarkdown>,
    );

    expect(container.querySelectorAll("a")).toHaveLength(1);
    expect(container.querySelector("a img")).toHaveAttribute(
      "src",
      "data:image/png;base64,iVBORw0KGgo=",
    );
  });

  it("blocks external links from replay, drops external titles, and strips userinfo", () => {
    const { container } = render(
      <SafeMarkdown>
        {'[docs](https://alice:secret@docs.example/page "External title")'}
      </SafeMarkdown>,
    );

    const anchor = container.querySelector("a");
    expect(anchor).toHaveAttribute("data-sentry-block", "");
    expect(anchor).toHaveClass("ph-no-capture");
    expect(anchor).toHaveAttribute("href", "https://docs.example/page");
    expect(anchor).not.toHaveAttribute("title");
  });

  it("keeps clean same-origin links unblocked in replay", () => {
    const { container } = render(
      <SafeMarkdown>{'[home](/dashboard/observe "Overview")'}</SafeMarkdown>,
    );

    const anchor = container.querySelector("a");
    expect(anchor).not.toHaveAttribute("data-sentry-block");
    expect(anchor).not.toHaveClass("ph-no-capture");
    expect(anchor).toHaveAttribute("title", "Overview");
  });
});

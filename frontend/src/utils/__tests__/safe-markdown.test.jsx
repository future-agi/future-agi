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
    expect(safeUrlTransform("https://x.example", "href", { tagName: "a" })).toBe(
      "https://x.example",
    );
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
      <SafeMarkdown>{"![dot](data:image/png;base64,iVBORw0KGgo=)"}</SafeMarkdown>,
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

  describe("Session Replay blocking", () => {
    // Synthetic credential links.
    const shareLink = "https://app.invalid/shared/c8x-shr9d8e7f6a";
    const inviteLink =
      "https://app.invalid/auth/jwt/invitation/accept/TVRJek5EVTI/c8x-inv5f2a1b3c";
    const resetLink =
      "https://app.invalid/auth/jwt/verify/TVRJek5EVTI/c8x-rst4d5e6f7a";
    const signedImage =
      "https://bucket-a.s3.amazonaws.com/cat.png?X-Amz-Signature=5d2f0c9a7b31";

    it("marks links and image links that carry a credential, and they still work", () => {
      const { container } = render(
        <SafeMarkdown>
          {[
            `[share](${shareLink})`,
            `[invite](${inviteLink})`,
            `[reset](${resetLink})`,
            `![shared image](${shareLink})`,
            `![signed image](${signedImage})`,
          ].join(" ")}
        </SafeMarkdown>,
      );

      for (const [name, href] of [
        ["share", shareLink],
        ["invite", inviteLink],
        ["reset", resetLink],
        ["shared image", shareLink],
        ["signed image", signedImage],
      ]) {
        const link = screen.getByRole("link", { name });
        expect(link).toHaveAttribute("data-sentry-block");
        expect(link).toHaveAttribute("href", href);
        expect(link).toHaveAttribute("target", "_blank");
      }
      expect(
        container.querySelectorAll("a[data-markdown-image-link]"),
      ).toHaveLength(2);
    });

    it("marks every external link and image link, and every mailto link", () => {
      const content =
        "[docs](https://docs.example/guide?page=2) ![pic](https://images.example/pic.png) [mail](mailto:team@example.com) [cdn](//cdn.example/x.png)";
      render(<SafeMarkdown>{content}</SafeMarkdown>);

      for (const name of ["docs", "pic", "mail", "cdn"]) {
        expect(screen.getByRole("link", { name })).toHaveAttribute(
          "data-sentry-block",
        );
      }
      expect(screen.getByRole("link", { name: "docs" })).toHaveAttribute(
        "href",
        "https://docs.example/guide?page=2",
      );
    });

    it("does not mark a same-origin app link or an in-page anchor", () => {
      const content = `[develop](/dashboard/develop?tab=2) [here](${window.location.origin}/dashboard) [top](#intro)`;
      render(<SafeMarkdown>{content}</SafeMarkdown>);

      for (const name of ["develop", "here", "top"]) {
        expect(screen.getByRole("link", { name })).not.toHaveAttribute(
          "data-sentry-block",
        );
      }
    });

    it("judges the resolved URL: a dot segment and a <base href>", () => {
      const token = "c8x-dot7a1b2c3d";
      render(<SafeMarkdown>{`[dot](/docs/../shared/${token})`}</SafeMarkdown>);
      expect(screen.getByRole("link", { name: "dot" })).toHaveAttribute(
        "data-sentry-block",
      );

      const base = document.createElement("base");
      base.setAttribute("href", "https://files.example/drop/");
      document.head.appendChild(base);
      try {
        render(
          <SafeMarkdown>{"[relative](report.csv?sig=c0ffee)"}</SafeMarkdown>,
        );
        expect(
          screen.getByRole("link", { name: "relative" }),
        ).toHaveAttribute("data-sentry-block");
      } finally {
        base.remove();
      }
    });

    it("writes a link without its user name and password, and no URL title on an image link", () => {
      const { container } = render(
        <SafeMarkdown>
          {
            "[file](https://reader:pw-9f8e7d@files.example/a.csv) ![shot](https://images.example/shot.png?sig=c0ffee)"
          }
        </SafeMarkdown>,
      );
      const file = screen.getByRole("link", { name: "file" });
      expect(file).toHaveAttribute("href", "https://files.example/a.csv");
      expect(file).toHaveAttribute("data-sentry-block");
      const shot = screen.getByRole("link", { name: "shot" });
      expect(shot).not.toHaveAttribute("title");
      expect(container.innerHTML).not.toContain("pw-9f8e7d");
    });

    it("drops any title on an external link; a same-origin link keeps one that names no URL", () => {
      // A signed URL encoded twice does not read as a URL.
      const twice = encodeURIComponent(
        encodeURIComponent("https://files.example/p?sig=c0ffee"),
      );
      const content = [
        '[docs](https://docs.example/guide "Plain words")',
        `[signed](https://docs.example/x "${twice}")`,
        '[mail](mailto:team@example.com "Write to us")',
        '[develop](/dashboard/develop "Develop page")',
        '[here](/dashboard "see https://files.example/p")',
      ].join(" ");
      const { container } = render(<SafeMarkdown>{content}</SafeMarkdown>);
      for (const name of ["docs", "signed", "mail", "here"]) {
        expect(screen.getByRole("link", { name })).not.toHaveAttribute(
          "title",
        );
      }
      expect(screen.getByRole("link", { name: "develop" })).toHaveAttribute(
        "title",
        "Develop page",
      );
      expect(container.innerHTML).not.toContain("c0ffee");
    });

    it("marks a same-origin link whose query holds search text or an encoded URL", () => {
      const signed = encodeURIComponent("https://files.example/p?sig=c0ffee");
      const content = `[skills](/dashboard/skills?search=quarterly) [file](/dashboard?file=${signed}) [develop](/dashboard/develop?tab=2)`;
      render(<SafeMarkdown>{content}</SafeMarkdown>);
      for (const name of ["skills", "file"]) {
        const link = screen.getByRole("link", { name });
        expect(link).toHaveAttribute("data-sentry-block");
        // The link still works.
        expect(link.getAttribute("href")).toContain("?");
      }
      expect(screen.getByRole("link", { name: "develop" })).not.toHaveAttribute(
        "data-sentry-block",
      );
    });

    it("renders and marks a link whose query decodes to half a surrogate pair, or holds an encoded URL outside a name=value parameter", () => {
      const signed = encodeURIComponent("https://files.example/p?sig=c0ffee");
      const content = [
        `[half](/dashboard?n=%5CuD800${signed})`,
        `[segment](/dashboard?tab=2&${signed})`,
        `[route](/dashboard#/viewer/${signed}?x=1)`,
      ].join(" ");
      expect(() =>
        render(<SafeMarkdown>{content}</SafeMarkdown>),
      ).not.toThrow();
      for (const name of ["half", "segment", "route"]) {
        const link = screen.getByRole("link", { name });
        expect(link).toHaveAttribute("data-sentry-block");
        // The link still works.
        expect(link.getAttribute("href")).toContain(signed);
      }
    });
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
});

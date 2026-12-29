import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent } from "src/utils/test-utils";

import TextBlock from "../TextBlock";
import ToolCallCard from "../ToolCallCard";

const mocks = vi.hoisted(() => ({ push: vi.fn() }));

vi.mock("src/routes/hooks/use-router", () => ({
  useRouter: () => ({ push: mocks.push }),
}));

// The same renderer serves assistant text and a tool call's expanded output.
const SURFACES = [
  [
    "assistant text",
    (markdown) => {
      render(<TextBlock content={markdown} />);
    },
  ],
  [
    "an expanded completed tool result",
    (markdown) => {
      render(
        <ToolCallCard
          toolCall={{
            call_id: "call-1",
            tool_name: "list_things",
            status: "completed",
            result_summary: "ok",
            result_full: markdown,
          }}
        />,
      );
      fireEvent.click(screen.getByText("list_things"));
    },
  ],
];

// Clicks, then reports whether the app's own handler called preventDefault.
// The document listener then cancels the click itself, so jsdom does not try
// to navigate.
const click = (link, init) => {
  let prevented;
  const observe = (event) => {
    prevented = event.defaultPrevented;
    event.preventDefault();
  };
  document.addEventListener("click", observe);
  fireEvent.click(link, init);
  document.removeEventListener("click", observe);
  return prevented;
};

describe.each(SURFACES)("Falcon links in %s", (_name, renderSurface) => {
  beforeEach(() => {
    mocks.push.mockClear();
  });

  it("routes an in-app path through the router without a page load", () => {
    renderSurface("Open [traces](/dashboard/observe?x=1#y) now");

    const link = screen.getByRole("link", { name: "traces" });
    expect(link).toHaveAttribute("href", "/dashboard/observe?x=1#y");
    expect(link).not.toHaveAttribute("target");

    expect(click(link)).toBe(true);
    expect(mocks.push).toHaveBeenCalledTimes(1);
    expect(mocks.push).toHaveBeenCalledWith("/dashboard/observe?x=1#y");
  });

  it("routes an absolute link on the app's own origin the same way", () => {
    renderSurface(`[traces](${window.location.origin}/dashboard/observe)`);

    expect(click(screen.getByRole("link", { name: "traces" }))).toBe(true);
    expect(mocks.push).toHaveBeenCalledWith("/dashboard/observe");
  });

  it.each([
    ["ctrl", { ctrlKey: true }],
    ["meta", { metaKey: true }],
    ["shift", { shiftKey: true }],
    ["middle", { button: 1 }],
  ])("leaves a %s-click on an in-app link to the browser", (_label, init) => {
    renderSurface("[traces](/dashboard/observe)");

    expect(click(screen.getByRole("link", { name: "traces" }), init)).toBe(
      false,
    );
    expect(mocks.push).not.toHaveBeenCalled();
  });

  it("opens an external link in a new tab, marked as external", () => {
    renderSurface("See [docs](https://docs.example/guide)");

    const link = screen.getByRole("link", { name: "docs" });
    expect(link).toHaveAttribute("href", "https://docs.example/guide");
    expect(link).toHaveAttribute("target", "_blank");
    expect(link.getAttribute("rel")).toContain("noopener");
    expect(link.getAttribute("rel")).toContain("noreferrer");
    expect(link.querySelector("[data-external-link-cue]")).not.toBeNull();

    click(link);
    expect(mocks.push).not.toHaveBeenCalled();
  });

  it.each([
    ["a static file", "/media/report.pdf"],
    ["an API path", "/api/x"],
    ["an auth page", "/auth/jwt/login"],
    ["a path that only starts like the dashboard", "/dashboards-old/x"],
    ["an absolute same-origin file", `${window.location.origin}/media/a.pdf`],
  ])("opens %s in a new tab instead of routing it", (_label, path) => {
    renderSurface(`[file](${path})`);

    const link = screen.getByRole("link", { name: "file" });
    expect(link).toHaveAttribute("target", "_blank");
    expect(link.getAttribute("rel")).toContain("noopener");
    expect(link.getAttribute("rel")).toContain("noreferrer");
    expect(link.querySelector("[data-external-link-cue]")).not.toBeNull();

    click(link);
    expect(mocks.push).not.toHaveBeenCalled();
  });

  it("renders an image inside an in-app link as one link, not nested links", () => {
    renderSurface(
      "[![chart](https://other.example/i.png)](/dashboard/observe)",
    );

    const links = screen.getAllByRole("link");
    expect(links).toHaveLength(1);
    expect(links[0]).toHaveAttribute("href", "/dashboard/observe");
    expect(links[0].querySelector("a")).toBeNull();
    // The external image is inert text inside the link.
    expect(document.querySelector('[href*="other.example"]')).toBeNull();
    expect(links[0].querySelector('[target="_blank"]')).toBeNull();
    expect(links[0]).not.toHaveAttribute("target");
    expect(links[0]).toHaveTextContent("chart");

    expect(click(links[0])).toBe(true);
    expect(mocks.push).toHaveBeenCalledTimes(1);
    expect(mocks.push).toHaveBeenCalledWith("/dashboard/observe");
  });

  it.each([
    ["ctrl", { ctrlKey: true }],
    ["meta", { metaKey: true }],
  ])(
    "does not intercept a %s-click on an in-app link holding an image",
    (_label, init) => {
      renderSurface(
        "[![chart](https://other.example/i.png)](/dashboard/observe)",
      );

      // The only anchor is the in-app one, so the browser opens that URL.
      const anchors = document.querySelectorAll("a");
      expect(anchors).toHaveLength(1);
      expect(anchors[0]).toHaveAttribute("href", "/dashboard/observe");

      expect(click(anchors[0], init)).toBe(false);
      expect(mocks.push).not.toHaveBeenCalled();
    },
  );

  it("routes the bare /dashboard page too", () => {
    renderSurface("[home](/dashboard)");

    expect(click(screen.getByRole("link", { name: "home" }))).toBe(true);
    expect(mocks.push).toHaveBeenCalledWith("/dashboard");
  });

  it("gives an in-app link no external cue", () => {
    renderSurface("[traces](/dashboard/observe)");

    const link = screen.getByRole("link", { name: "traces" });
    expect(link.querySelector("[data-external-link-cue]")).toBeNull();
  });

  it.each([
    ["a javascript: link", "[run it](javascript:alert(1))", "run it"],
    ["a protocol-relative link", "[evil](//evil.test/steal)", "evil"],
    ["a data: link", "[blob](data:text/html;base64,PHA+)", "blob"],
  ])("shows %s as plain text, not a link", (_label, markdown, text) => {
    renderSurface(markdown);

    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.getByText(text)).toBeInTheDocument();
  });
});

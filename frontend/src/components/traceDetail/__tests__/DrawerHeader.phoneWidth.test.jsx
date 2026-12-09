import React from "react";
import { render, screen, fireEvent, within } from "src/utils/test-utils";
import { describe, expect, it, vi } from "vitest";
import DrawerHeader from "../DrawerHeader";
import { cssAtWidth } from "./phoneWidth.helpers";

vi.mock("src/components/iconify", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ icon }) => <span data-icon={icon} />,
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

// Traces from one app share their start, so the end tells them apart.
const TRACE_ID = "34e7143f-b92d-49a3-b5c6-54137a9e0c11";
const MOVED = [
  "Fullscreen",
  "Open in new tab",
  "Download raw data",
  "Share trace",
];

const handlers = () => ({
  onClose: vi.fn(),
  onFullscreen: vi.fn(),
  onOpenNewTab: vi.fn(),
  onDownload: vi.fn(),
  onShare: vi.fn(),
  onCompare: vi.fn(),
});

// What hides or shows a header button: the box around it.
const shownAt = (button, width) =>
  cssAtWidth(button.parentElement, "display", width) !== "none";
const button = (name) => screen.getByRole("button", { name, hidden: true });

describe("trace drawer header at phone width", () => {
  it("cuts the Trace ID in the middle and keeps its end and copy button in view", () => {
    render(<DrawerHeader open traceId={TRACE_ID} {...handlers()} />);

    const middle = screen.getByTitle(TRACE_ID);
    expect(cssAtWidth(middle, "display", 390)).toBe("inline-flex");

    const head = screen.getByTestId("trace-id-head");
    const tail = screen.getByTestId("trace-id-tail");
    expect(window.getComputedStyle(head).textOverflow).toBe("ellipsis");
    expect(tail).toHaveTextContent(TRACE_ID.slice(-8));
    expect(window.getComputedStyle(tail).flexShrink).toBe("0");
    expect(middle.textContent).toBe(TRACE_ID);
    expect(cssAtWidth(button("Copy Trace ID"), "flex-shrink", 390)).toBe("0");
  });

  it("puts the secondary actions in a More menu and keeps Compare and Close in the bar", () => {
    const h = handlers();
    render(<DrawerHeader open traceId={TRACE_ID} {...h} />);

    for (const name of MOVED) {
      expect(shownAt(button(name), 390)).toBe(false);
    }
    expect(shownAt(button("More actions"), 390)).toBe(true);
    expect(cssAtWidth(button("Compare"), "display", 390)).not.toBe("none");
    expect(cssAtWidth(button("Close (Esc)"), "display", 390)).not.toBe("none");

    fireEvent.click(button("More actions"));
    const menu = screen.getByRole("menu");
    for (const name of MOVED) {
      expect(within(menu).getByRole("menuitem", { name })).toBeInTheDocument();
    }
    fireEvent.click(
      within(menu).getByRole("menuitem", { name: "Share trace" }),
    );
    expect(h.onShare).toHaveBeenCalledTimes(1);
  });

  it("keeps the desktop header unchanged", () => {
    render(<DrawerHeader open traceId={TRACE_ID} {...handlers()} />);

    for (const name of MOVED) {
      expect(shownAt(button(name), 1440)).toBe(true);
      expect(screen.getByRole("button", { name })).toBeVisible();
    }
    expect(shownAt(button("More actions"), 1440)).toBe(false);
    // From sm up the ID is the plain nowrap line it was before the phone
    // layout; its two parts are inline text.
    const id = screen.getByTitle(TRACE_ID);
    expect(cssAtWidth(id, "display", 1440)).not.toBe("inline-flex");
    expect(cssAtWidth(id, "display", 1440)).not.toBe("none");
    expect(window.getComputedStyle(id).whiteSpace).toBe("nowrap");
    expect(window.getComputedStyle(id).textOverflow).toBe("ellipsis");
    expect(id.textContent).toBe(TRACE_ID);
  });

  it("puts the Trace ID in the page once, so a lookup by its text finds one element", () => {
    render(<DrawerHeader open traceId={TRACE_ID} {...handlers()} />);
    // An element matches a text lookup when its text is the whole ID and no
    // child's text is (how an end-to-end text locator resolves it, hidden
    // elements included).
    const hits = [...document.body.querySelectorAll("*")].filter(
      (el) =>
        el.textContent === TRACE_ID &&
        ![...el.children].some((c) => c.textContent === TRACE_ID),
    );
    expect(hits).toHaveLength(1);
  });

  it("shows a short Trace ID once, as plain text", () => {
    render(<DrawerHeader open traceId="trace-1" {...handlers()} />);
    expect(screen.getAllByText("trace-1")).toHaveLength(1);
    expect(screen.queryByTestId("trace-id-tail")).toBeNull();
  });
});

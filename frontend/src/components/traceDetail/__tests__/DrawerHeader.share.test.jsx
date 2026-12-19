import React from "react";
import { render } from "src/utils/test-utils";
import { describe, expect, it, vi } from "vitest";
import DrawerHeader from "../DrawerHeader";
import { TraceTopicContext } from "../traceTopicContext";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

// Looked up by accessible name (the icons are a design-system detail).
const shareButton = (container) =>
  container.querySelector('[aria-label="Share trace"]');
const newTabButton = (container) =>
  container.querySelector('[aria-label="Open in new tab"]');

describe("trace drawer header actions", () => {
  it("offers share and open-in-new-tab when the host handles them", () => {
    const { container } = render(
      <DrawerHeader
        open
        onClose={vi.fn()}
        onShare={vi.fn()}
        onOpenNewTab={vi.fn()}
      />,
    );

    expect(shareButton(container)).not.toBeNull();
    expect(newTabButton(container)).not.toBeNull();
  });

  it("offers neither when the host hands over no handler", () => {
    const { container } = render(<DrawerHeader open onClose={vi.fn()} />);

    expect(shareButton(container)).toBeNull();
    expect(newTabButton(container)).toBeNull();
  });
});

describe("trace drawer header topic", () => {
  // As the session drawer does, when the opener knows the trace's topic.
  it("shows the topic it was handed, leading to it", () => {
    const { getByRole } = render(
      <DrawerHeader
        open
        onClose={vi.fn()}
        topic={{ name: "Fix a test", href: "/dashboard/insights/p1/topics" }}
      />,
    );

    expect(getByRole("link", { name: "Topic: Fix a test" })).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/topics",
    );
  });

  it("shows the topic its opener gives through the context", () => {
    const { getByRole } = render(
      <TraceTopicContext.Provider
        value={{ name: "Refund status", href: "/dashboard/insights/p1" }}
      >
        <DrawerHeader open onClose={vi.fn()} />
      </TraceTopicContext.Provider>,
    );

    expect(
      getByRole("link", { name: "Topic: Refund status" }),
    ).toBeInTheDocument();
  });

  it("shows no topic when it is handed none", () => {
    const { queryByText } = render(<DrawerHeader open onClose={vi.fn()} />);

    expect(queryByText(/^Topic:/)).toBeNull();
  });
});

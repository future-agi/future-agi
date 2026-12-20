import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen, fireEvent } from "src/utils/test-utils";
import ContentUnavailableChip from "../ContentUnavailableChip";
import { CONTENT_UNAVAILABLE_VALUE } from "../contentUnavailable";

const CHIP = "content-unavailable-chip";

describe("ContentUnavailableChip", () => {
  it("unit: shows the chip when a side is unavailable", () => {
    render(<ContentUnavailableChip sides={["input"]} />);
    expect(screen.getByTestId(CHIP)).toBeInTheDocument();
    expect(
      screen.getByText("Full content unavailable — preview shown"),
    ).toBeInTheDocument();
  });

  it("unit: renders nothing when the span has full content", () => {
    const { container, unmount } = render(
      <ContentUnavailableChip sides={[]} />,
    );
    expect(container).toBeEmptyDOMElement();
    unmount();

    render(<ContentUnavailableChip />);
    expect(screen.queryByTestId(CHIP)).toBeNull();
  });

  it("unit: ignores unknown side names", () => {
    const { container } = render(
      <ContentUnavailableChip sides={["metadata"]} />,
    );
    expect(screen.queryByTestId(CHIP)).toBeNull();
    expect(container).toBeEmptyDOMElement();
  });
});

// List cells, their tooltips and instant-eval rows hide the preview, so they
// pass previewShown={false}.
describe("ContentUnavailableChip where no preview is shown", () => {
  it("unit: labels the chip without saying a preview is shown", () => {
    render(<ContentUnavailableChip sides={["input"]} previewShown={false} />);
    expect(screen.getByText(CONTENT_UNAVAILABLE_VALUE)).toBeInTheDocument();
    expect(screen.getByText("Full content unavailable")).toBeInTheDocument();
    expect(screen.queryByText(/preview/)).toBeNull();
  });

  it("unit: compact labels its icon the same way", () => {
    render(
      <ContentUnavailableChip sides={["input"]} compact previewShown={false} />,
    );
    expect(screen.getByTestId(CHIP)).toHaveAttribute(
      "aria-label",
      CONTENT_UNAVAILABLE_VALUE,
    );
    expect(screen.queryByText(CONTENT_UNAVAILABLE_VALUE)).toBeNull();
  });

  it("unit: the title drops the preview sentence", async () => {
    render(
      <ContentUnavailableChip
        sides={["input"]}
        subject="trace"
        previewShown={false}
      />,
    );
    fireEvent.mouseOver(screen.getByTestId(CHIP));
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent(
      "The full input of this trace could not be loaded.",
    );
    expect(tooltip).not.toHaveTextContent(/preview/);
  });

  it("unit: by default the title says the text is a preview", async () => {
    render(<ContentUnavailableChip sides={["input"]} subject="trace" />);
    fireEvent.mouseOver(screen.getByTestId(CHIP));
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent(
      "The full input of this trace could not be loaded. The text shown is a shortened preview.",
    );
  });
});

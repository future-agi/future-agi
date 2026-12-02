import { describe, expect, it } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import ContentUnavailableChip from "../ContentUnavailableChip";
import { CONTENT_UNAVAILABLE_VALUE } from "../contentUnavailable";

describe("ContentUnavailableChip", () => {
  it("unit: shows the chip when a side's full content is unavailable", () => {
    render(<ContentUnavailableChip sides={["input"]} />);
    expect(screen.getByTestId("content-unavailable-chip")).toBeInTheDocument();
    expect(
      screen.getByText("Full content unavailable — preview shown"),
    ).toBeInTheDocument();
  });

  it("unit: renders nothing for spans with full content", () => {
    const { container } = render(<ContentUnavailableChip sides={[]} />);
    expect(container).toBeEmptyDOMElement();
    render(<ContentUnavailableChip />);
    expect(screen.queryByTestId("content-unavailable-chip")).toBeNull();
  });

  it("unit: ignores unknown side names", () => {
    render(<ContentUnavailableChip sides={["metadata"]} />);
    expect(screen.queryByTestId("content-unavailable-chip")).toBeNull();
  });
});

// Surfaces that hide the preview (list cells, their tooltips, instant-eval
// rows) pass previewShown={false}: the chip must not claim a preview is shown.
describe("ContentUnavailableChip where no preview is shown", () => {
  it("unit: labels the chip without saying a preview is shown", () => {
    render(<ContentUnavailableChip sides={["input"]} previewShown={false} />);
    expect(screen.getByText(CONTENT_UNAVAILABLE_VALUE)).toBeInTheDocument();
    expect(screen.queryByText(/preview/)).toBeNull();
  });

  it("unit: compact labels its icon the same way", () => {
    render(
      <ContentUnavailableChip
        sides={["output"]}
        compact
        previewShown={false}
      />,
    );
    expect(screen.getByTestId("content-unavailable-chip")).toHaveAttribute(
      "aria-label",
      CONTENT_UNAVAILABLE_VALUE,
    );
  });

  it("unit: its title drops the preview sentence", async () => {
    render(
      <ContentUnavailableChip
        sides={["input"]}
        subject="trace"
        previewShown={false}
      />,
    );
    fireEvent.mouseOver(screen.getByTestId("content-unavailable-chip"));
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent(
      "The full input of this trace could not be loaded.",
    );
    expect(tooltip).not.toHaveTextContent(/preview/);
  });

  it("unit: by default its title says the text is a preview", async () => {
    render(<ContentUnavailableChip sides={["input"]} subject="trace" />);
    fireEvent.mouseOver(screen.getByTestId("content-unavailable-chip"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "The full input of this trace could not be loaded. The text shown is a shortened preview.",
    );
  });
});

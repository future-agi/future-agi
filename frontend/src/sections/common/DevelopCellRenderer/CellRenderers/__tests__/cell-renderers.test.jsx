/* eslint-disable react/prop-types */
import React from "react";
import { format } from "date-fns";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import DatetimeCellRenderer from "../DatetimeCellRenderer";
import JsonCellRenderer from "../JsonCellRenderer";
import TextArrayJsonCellRenderer from "../TextArrayJsonCellRenderer";

vi.mock("@textea/json-viewer", () => ({
  defineDataType: (config) => config,
  JsonViewer: ({ value }) => (
    <pre data-testid="json-viewer">{JSON.stringify(value)}</pre>
  ),
}));

vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => <>{children}</>,
}));

const rendererProps = {
  formattedValueReason: () => "",
  valueReason: [],
};

describe("Prompt text cells", () => {
  const promptCell = (value) => (
    <TextArrayJsonCellRenderer
      {...rendererProps}
      originType="run_prompt"
      value={value}
    />
  );

  it("shows a lone double quote between ordinary answers", () => {
    const values = ["before", '"', "after"];
    render(
      <table>
        <tbody>
          <tr>
            {values.map((value) => (
              <td key={value}>{promptCell(value)}</td>
            ))}
          </tr>
        </tbody>
      </table>,
    );

    const cells = screen.getAllByRole("cell");
    expect(cells.map((cell) => cell.textContent)).toEqual(values);
  });

  it.each([
    ['a "quoted" word', 'a "quoted" word'],
    ['say "yes"', 'say "yes"'],
    [String.raw`\"yes\"`, '"yes"'],
    [String.raw`"say \"yes\""`, 'say "yes"'],
    ['"wrapped"', "wrapped"],
    ['  "  ', '"'],
    ["", ""],
    ["   ", "–"],
    [null, ""],
  ])("renders %j as %j", (value, expected) => {
    const { container } = render(promptCell(value));
    expect(container.textContent).toBe(expected);
  });
});

describe("DatetimeCellRenderer", () => {
  it("renders blank date values as blank cells instead of Invalid Date", () => {
    const { rerender } = render(
      <DatetimeCellRenderer value="" {...rendererProps} />,
    );
    expect(screen.queryByText("Invalid Date")).not.toBeInTheDocument();

    rerender(<DatetimeCellRenderer value={null} {...rendererProps} />);
    expect(screen.queryByText("Invalid Date")).not.toBeInTheDocument();

    rerender(<DatetimeCellRenderer value={undefined} {...rendererProps} />);
    expect(screen.queryByText("Invalid Date")).not.toBeInTheDocument();
  });

  it("renders date-only values without adding a midnight time", () => {
    render(<DatetimeCellRenderer value="2026-01-29" {...rendererProps} />);

    expect(screen.getByText("29/01/2026")).toBeInTheDocument();
    expect(screen.queryByText(/00:00/)).not.toBeInTheDocument();
  });

  it("keeps an ISO date-only value on the same day in any timezone", () => {
    const date = new Date(2026, 0, 29);

    render(<DatetimeCellRenderer value="2026-01-29" {...rendererProps} />);

    expect(screen.getByText(format(date, "dd/MM/yyyy"))).toBeInTheDocument();
  });

  it("keeps the time for timestamps", () => {
    const { rerender } = render(
      <DatetimeCellRenderer value="2026-01-29T14:30:00" {...rendererProps} />,
    );
    expect(screen.getByLabelText("29/01/2026 14:30")).toBeInTheDocument();

    rerender(
      <DatetimeCellRenderer value="2026-01-29T00:00:00" {...rendererProps} />,
    );
    expect(screen.getByLabelText("29/01/2026 00:00")).toBeInTheDocument();
  });

  it("shows Invalid Date for an impossible calendar date", () => {
    render(<DatetimeCellRenderer value="2026-02-31" {...rendererProps} />);

    expect(screen.getByText("Invalid Date")).toBeInTheDocument();
  });

  it("keeps showing Invalid Date for non-empty malformed date values", () => {
    render(<DatetimeCellRenderer value="not-a-date" {...rendererProps} />);

    expect(screen.getByText("Invalid Date")).toBeInTheDocument();
  });
});

describe("JsonCellRenderer", () => {
  it("parses valid JSON strings into a typed summary (R2 P6)", () => {
    render(
      <JsonCellRenderer
        value='{"notes":"hello","count":2}'
        {...rendererProps}
      />,
    );

    expect(screen.getByText("{2 keys}")).toBeInTheDocument();
    expect(screen.getByText("notes: hello")).toBeInTheDocument();
    expect(screen.getByText("count: 2")).toBeInTheDocument();
  });

  it("renders blank JSON strings as blank cells", () => {
    render(<JsonCellRenderer value="  " {...rendererProps} />);

    expect(screen.queryByTestId("json-viewer")).not.toBeInTheDocument();
  });

  it("renders non-JSON strings as plain text instead of treating them as viewer errors", () => {
    render(
      <JsonCellRenderer value="plain annotation note" {...rendererProps} />,
    );

    expect(screen.getByText("plain annotation note")).toBeInTheDocument();
    expect(screen.queryByTestId("json-viewer")).not.toBeInTheDocument();
  });
});

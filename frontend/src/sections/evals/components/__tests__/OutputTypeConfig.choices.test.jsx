import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import OutputTypeConfig from "../OutputTypeConfig";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const baseProps = {
  outputType: "deterministic",
  passThreshold: 0.5,
  multiChoice: false,
  onOutputTypeChange: vi.fn(),
  onChoiceScoresChange: vi.fn(),
  onPassThresholdChange: vi.fn(),
  onMultiChoiceChange: vi.fn(),
};

beforeEach(() => vi.clearAllMocks());

describe("OutputTypeConfig choice validation", () => {
  it("rejects duplicate choice names on rename and restores the original label", () => {
    render(
      <OutputTypeConfig
        {...baseProps}
        choiceScores={{ Pass: 1, Fail: 0 }}
      />,
    );

    const inputs = screen.getAllByPlaceholderText("Choice name");
    expect(inputs).toHaveLength(2);

    fireEvent.change(inputs[1], { target: { value: "pass" } });
    fireEvent.blur(inputs[1]);

    expect(baseProps.onChoiceScoresChange).not.toHaveBeenCalled();
    expect(inputs[1]).toHaveValue("Fail");
    expect(screen.getByText("Choice name already exists")).toBeInTheDocument();
  });

  it("picks the next unused default choice name when adding a choice", () => {
    render(
      <OutputTypeConfig
        {...baseProps}
        choiceScores={{ "Choice 2": 0.5 }}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /Add Choice/i }));

    expect(baseProps.onChoiceScoresChange).toHaveBeenCalledWith({
      "Choice 2": 0.5,
      "Choice 3": 0.5,
    });
  });
});

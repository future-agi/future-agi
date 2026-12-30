import { useState } from "react";
import PropTypes from "prop-types";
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
  // The form as its hosts keep it: scores in state, Save held by the error.
  function Host({ initial, outputType = "deterministic", onSave }) {
    const [scores, setScores] = useState(initial);
    const [error, setError] = useState("");
    return (
      <>
        <OutputTypeConfig
          {...baseProps}
          outputType={outputType}
          choiceScores={scores}
          onChoiceScoresChange={setScores}
          onChoiceErrorChange={setError}
        />
        <button disabled={Boolean(error)} onClick={() => onSave(scores)}>
          Save
        </button>
        <output aria-label="why">{error}</output>
      </>
    );
  }
  Host.propTypes = {
    initial: PropTypes.object,
    outputType: PropTypes.string,
    onSave: PropTypes.func,
  };
  const names = () => screen.getAllByPlaceholderText("Choice name");
  const rename = (input, value) => {
    fireEvent.change(input, { target: { value } });
    fireEvent.blur(input);
  };

  it.each([
    ["Choices", "deterministic", "Yes"],
    ["Choices", "deterministic", " yes "],
    ["Scoring", "percentage", "YES"],
  ])(
    "%s: refuses a repeated name beside it and holds Save (%s %j)",
    (_, outputType, typed) => {
      const onSave = vi.fn();
      render(
        <Host
          outputType={outputType}
          initial={{ Yes: 1, "Choice 2": 0 }}
          onSave={onSave}
        />,
      );
      expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();

      rename(names()[1], typed);

      // What was typed stays on screen: nothing is renamed behind it.
      expect(names()[1]).toHaveValue(typed);
      expect(names()[1]).toBeInvalid();
      expect(names()[0]).toBeValid();
      expect(screen.getByText("Choice name already exists")).toBeVisible();
      expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
      expect(screen.getByLabelText("why")).toHaveTextContent(/must be unique/);

      // Renaming the other choice frees the name.
      rename(names()[0], "Maybe");
      expect(screen.queryByText("Choice name already exists")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      expect(onSave).toHaveBeenCalledWith({ Maybe: 1, [typed.trim()]: 0 });
    },
  );

  it("needs two choices before Save", () => {
    render(<Host initial={{ Yes: 1 }} onSave={vi.fn()} />);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Add at least two choices.",
    );
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: /Add Choice/i }));
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("never holds a form whose choices cannot be edited", () => {
    const onChoiceErrorChange = vi.fn();
    render(
      <OutputTypeConfig
        {...baseProps}
        disabled
        choiceScores={{ Yes: 1 }}
        onChoiceErrorChange={onChoiceErrorChange}
      />,
    );
    expect(onChoiceErrorChange).toHaveBeenLastCalledWith("");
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

  it("keeps the DOM value attribute anchored to the committed label until blur", () => {
    const onSave = vi.fn();
    const { container } = render(
      <Host initial={{ Alpha: 1, Beta: 0 }} onSave={onSave} />,
    );

    const betaInput = container.querySelector(
      'input[placeholder="Choice name"][value="Beta"]',
    );
    expect(betaInput).not.toBeNull();

    fireEvent.change(betaInput, { target: { value: "Gamma" } });
    // Before blur, the selector anchored to the committed label still resolves.
    expect(
      container.querySelector('input[placeholder="Choice name"][value="Beta"]'),
    ).toBe(betaInput);
    expect(betaInput).toHaveValue("Gamma");

    fireEvent.blur(betaInput);
    expect(
      container.querySelector('input[placeholder="Choice name"][value="Gamma"]'),
    ).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(onSave).toHaveBeenCalledWith({ Alpha: 1, Gamma: 0 });
  });
});

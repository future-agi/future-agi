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
      <OutputTypeConfig {...baseProps} choiceScores={{ "Choice 2": 0.5 }} />,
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
      container.querySelector(
        'input[placeholder="Choice name"][value="Gamma"]',
      ),
    ).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(onSave).toHaveBeenCalledWith({ Alpha: 1, Gamma: 0 });
  });
});

describe("OutputTypeConfig choice being typed", () => {
  it.each(["deterministic", "percentage"])(
    "%s: reports a new name before the field loses focus, and renames on blur",
    (outputType) => {
      const onChoiceDraftChange = vi.fn();
      render(
        <OutputTypeConfig
          {...baseProps}
          outputType={outputType}
          choiceScores={{ Yes: 1, No: 0 }}
          onChoiceDraftChange={onChoiceDraftChange}
        />,
      );
      const [first] = screen.getAllByPlaceholderText("Choice name");

      fireEvent.change(first, { target: { value: "Yes!" } });
      expect(onChoiceDraftChange).toHaveBeenCalledTimes(1);
      expect(baseProps.onChoiceScoresChange).not.toHaveBeenCalled();

      fireEvent.blur(first);
      expect(baseProps.onChoiceScoresChange).toHaveBeenCalledWith({
        "Yes!": 1,
        No: 0,
      });
    },
  );

  it.each(["", "   ", "Yes "])(
    "does not report %j, which renames nothing",
    (typed) => {
      const onChoiceDraftChange = vi.fn();
      render(
        <OutputTypeConfig
          {...baseProps}
          choiceScores={{ Yes: 1, No: 0 }}
          onChoiceDraftChange={onChoiceDraftChange}
        />,
      );
      const [first] = screen.getAllByPlaceholderText("Choice name");
      fireEvent.change(first, { target: { value: typed } });
      expect(onChoiceDraftChange).not.toHaveBeenCalled();
    },
  );
});

describe("OutputTypeConfig output type switch", () => {
  // The form as its hosts keep it, with the choice_scores they send.
  function Form({ outputType = "pass_fail", scores = {}, isJevModel, onSave }) {
    const [type, setType] = useState(outputType);
    const [choices, setChoices] = useState(scores);
    const [error, setError] = useState("");
    return (
      <>
        <OutputTypeConfig
          {...baseProps}
          isJevModel={isJevModel}
          outputType={type}
          onOutputTypeChange={setType}
          choiceScores={choices}
          onChoiceScoresChange={setChoices}
          onChoiceErrorChange={setError}
        />
        <button
          disabled={Boolean(error)}
          onClick={() =>
            onSave({
              output_type: type,
              choice_scores: Object.keys(choices).length > 0 ? choices : null,
            })
          }
        >
          Save
        </button>
      </>
    );
  }
  Form.propTypes = {
    outputType: PropTypes.string,
    scores: PropTypes.object,
    isJevModel: PropTypes.bool,
    onSave: PropTypes.func,
  };
  const pick = (name) => fireEvent.click(screen.getByRole("radio", { name }));
  const save = () =>
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
  const rows = () => screen.queryAllByPlaceholderText("Choice name");

  it("saves a new Scoring eval without any choice", () => {
    const onSave = vi.fn();
    render(<Form onSave={onSave} />);
    pick("Scoring");
    expect(rows()).toHaveLength(0);
    save();
    expect(onSave).toHaveBeenCalledWith({
      output_type: "percentage",
      choice_scores: null,
    });
  });

  it.each([
    ["the default row Choices adds", "pass_fail", {}],
    ["a full choice list", "deterministic", { Yes: 1, No: 0 }],
  ])(
    "drops %s when Scoring is picked after Choices",
    (_, outputType, scores) => {
      const onSave = vi.fn();
      render(<Form outputType={outputType} scores={scores} onSave={onSave} />);
      if (outputType !== "deterministic") pick("Choices");
      expect(rows().length).toBeGreaterThan(0);
      pick("Scoring");
      expect(rows()).toHaveLength(0);
      save();
      expect(onSave).toHaveBeenCalledWith({
        output_type: "percentage",
        choice_scores: null,
      });
    },
  );

  it("drops a choice left behind by Pass/fail, also for a Jev model", () => {
    const onSave = vi.fn();
    render(<Form isJevModel scores={{ "Choice 1": 0.5 }} onSave={onSave} />);
    pick("Scoring");
    save();
    expect(onSave).toHaveBeenCalledWith({
      output_type: "percentage",
      choice_scores: null,
    });
  });

  it("still starts Choices with one row", () => {
    render(<Form onSave={vi.fn()} />);
    pick("Choices");
    expect(rows()).toHaveLength(1);
    expect(rows()[0]).toHaveValue("Choice 1");
  });

  it("keeps choices added in Scoring, but holds Save while there is only one", () => {
    const onSave = vi.fn();
    render(<Form onSave={onSave} />);
    pick("Scoring");
    const add = screen.getByRole("button", { name: /Add Choice/i });
    fireEvent.click(add);
    expect(screen.getByRole("alert")).toHaveTextContent(/Add a second choice/);
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    fireEvent.click(add);
    expect(screen.queryByRole("alert")).toBeNull();
    save();
    expect(onSave).toHaveBeenCalledWith({
      output_type: "percentage",
      choice_scores: { "Choice 1": 0.5, "Choice 2": 0.5 },
    });
  });
});

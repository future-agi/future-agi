import { describe, it, expect, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import { CustomJsonInput } from "../TestPlayground";

vi.mock("../CodeEditor", () => ({
  default: ({ value }) => <textarea readOnly value={value} />,
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { post: vi.fn() },
}));

// xs values come out at every width ("base"); sm and up override them.
const SM_UP = "@media(min-width:600px)";
const LONG =
  "customer_support_conversation_transcript_with_full_agent_handoff_history";

function mountRow() {
  render(
    <CustomJsonInput
      variables={[LONG]}
      inputValues={{}}
      onInputChange={vi.fn()}
    />,
  );
  const text = screen.getByText(LONG, { selector: ".MuiTypography-root" });
  const chip = text.parentElement;
  const row = chip.parentElement;
  const select = row.lastElementChild;
  return { text, chip, row, select };
}

describe("Custom test variable mapping rows on a phone", () => {
  it("wraps a long variable inside its chip and gives the column select its own full-width line", () => {
    const { text, chip, row, select } = mountRow();
    expect(rulesOf(row).base).toMatchObject({ "flex-wrap": "wrap" });
    expect(rulesOf(chip).base).toMatchObject({
      "min-width": "0",
      "max-width": "100%",
    });
    expect(rulesOf(text).base).toMatchObject({
      "min-width": "0",
      "overflow-wrap": "anywhere",
    });
    expect(text).toHaveAttribute("title", LONG);
    // The row arrow would point at nothing once the select wraps below.
    expect(rulesOf(chip.nextElementSibling).base).toMatchObject({
      display: "none",
    });
    expect(rulesOf(select).base).toMatchObject({
      "flex-basis": "100%",
      "min-width": "0",
    });
  });

  it("keeps the one-line row with a 120px chip and a growing select from sm up", () => {
    const { text, chip, row, select } = mountRow();
    expect(rulesOf(row)[SM_UP]).toMatchObject({ "flex-wrap": "nowrap" });
    expect(rulesOf(text)[SM_UP]).toMatchObject({
      "min-width": "auto",
      "overflow-wrap": "normal",
    });
    expect(rulesOf(chip.nextElementSibling)[SM_UP]).toMatchObject({
      display: "block",
    });
    expect(rulesOf(chip)[SM_UP]).toMatchObject({
      "min-width": "120px",
      "max-width": "none",
    });
    expect(rulesOf(select)[SM_UP]).toMatchObject({ "flex-basis": "0%" });
  });
});

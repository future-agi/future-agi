import { describe, expect, it } from "vitest";
import { createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { answerColor, problemAnswerColor } from "../results/answerColors";

const theme = createTheme({ palette: palette("light") });
const yesNo = { answerType: "yes_no", labels: ["Yes", "No"] };

// The hub's question rail draws the answer you want less of in red and the
// other grey, so a Yes that is bad never reads as the good one.
describe("an answer's colour beside its problem answer", () => {
  it("draws the problem answer red and the other grey", () => {
    const badYes = { ...yesNo, problemAnswer: "Yes" };
    expect(problemAnswerColor(badYes, "Yes", theme)).toBe(
      theme.palette.status.danger.solid,
    );
    expect(problemAnswerColor(badYes, "No", theme)).toBe(
      theme.palette.text.disabled,
    );
    const badNo = { ...yesNo, problemAnswer: "No" };
    expect(problemAnswerColor(badNo, "No", theme)).toBe(
      theme.palette.status.danger.solid,
    );
  });

  it("keeps each answer's own colour without a problem answer", () => {
    expect(problemAnswerColor(yesNo, "Yes", theme)).toBe(
      answerColor(yesNo, "Yes", theme),
    );
    const categories = {
      answerType: "category",
      labels: ["Refund", "Other"],
      problemAnswer: "Refund",
    };
    expect(problemAnswerColor(categories, "Refund", theme)).toBe(
      answerColor(categories, "Refund", theme),
    );
  });
});

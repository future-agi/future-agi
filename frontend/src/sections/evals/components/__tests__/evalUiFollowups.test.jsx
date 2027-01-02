/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import OutputTypeConfig from "../OutputTypeConfig";
import { parseParamOptions } from "../../utils/parseParamOptions";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid={`icon-${icon}`} />,
}));

vi.mock("src/components/tooltip/CustomTooltip", () => ({
  default: ({ children }) => <>{children}</>,
}));

vi.mock("src/components/RequiredMark", () => ({
  default: () => <span>*</span>,
}));

vi.mock("src/components/status-badge/StatusBadge", () => ({
  default: ({ role, label }) => (
    <span data-testid={`status-badge-${label}`} data-role={role}>
      {label}
    </span>
  ),
}));

const theme = createTheme();

describe("OutputTypeConfig score direction toggle", () => {
  it("inverts StatusBadge roles when lower-is-better is enabled without mutating scores", () => {
    const onChoiceScoresChange = vi.fn();

    render(
      <ThemeProvider theme={theme}>
        <OutputTypeConfig
          outputType="percentage"
          onOutputTypeChange={vi.fn()}
          choiceScores={{ Safe: 0, Toxic: 1 }}
          onChoiceScoresChange={onChoiceScoresChange}
          passThreshold={0.5}
          onPassThresholdChange={vi.fn()}
        />
      </ThemeProvider>,
    );

    expect(screen.getByTestId("status-badge-0.0")).toHaveAttribute(
      "data-role",
      "danger",
    );
    expect(screen.getByTestId("status-badge-1.0")).toHaveAttribute(
      "data-role",
      "success",
    );

    const toggle = screen.getByRole("checkbox", {
      name: /low score is good/i,
    });
    fireEvent.click(toggle);

    expect(screen.getByTestId("status-badge-0.0")).toHaveAttribute(
      "data-role",
      "success",
    );
    expect(screen.getByTestId("status-badge-1.0")).toHaveAttribute(
      "data-role",
      "danger",
    );
    expect(onChoiceScoresChange).not.toHaveBeenCalled();
  });
});

describe("parseParamOptions", () => {
  it("extracts comma-separated options and remaining helper text", () => {
    expect(
      parseParamOptions(
        "PII entity types to detect. Options: email, phone, ssn",
      ),
    ).toEqual({
      options: ["email", "phone", "ssn"],
      helper: "PII entity types to detect.",
    });
  });

  it("returns empty options when description has no Options clause", () => {
    expect(parseParamOptions("Maximum allowed edit distance.")).toEqual({
      options: [],
      helper: "Maximum allowed edit distance.",
    });
  });
});

import React from "react";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it } from "vitest";
import { render as renderWithProviders } from "src/utils/test-utils";
import AnnotatorPerformace from "../AnnotatorPerformace";

const theme = createTheme({
  palette: {
    pink: { 500: "#ec4899" },
    background: { neutral: "#f5f5f5", paper: "#ffffff" },
  },
});

describe("AnnotatorPerformace avg time formatting", () => {
  it("renders 'unknown' when avgTime is NaN, null, or undefined and formatted mins when finite", () => {
    render(
      <ThemeProvider theme={theme}>
        <AnnotatorPerformace
          annotatorList={[
            { name: "Alice Rivera", annotations: 12, avgTime: Number.NaN },
            { name: "Bob Chen", annotations: 5, avgTime: null },
            { name: "Carol Patel", annotations: 8, avgTime: 1.75 },
          ]}
        />
      </ThemeProvider>,
    );

    const unknowns = screen.getAllByText("unknown");
    expect(unknowns).toHaveLength(2);
    expect(screen.getByText("1.75 mins")).toBeInTheDocument();
    expect(screen.queryByText(/NaN/)).not.toBeInTheDocument();
    expect(screen.queryByText("0 mins")).not.toBeInTheDocument();
  });
});

describe("AnnotatorPerformace", () => {
  it("renders unknown when avgTime is NaN, null, or undefined and mins when finite", () => {
    renderWithProviders(
      <AnnotatorPerformace
        annotatorList={[
          { name: "Alice Rivera", annotations: 12, avgTime: Number.NaN },
          { name: "Bob Chen", annotations: 5, avgTime: null },
          { name: "Carol Patel", annotations: 8, avgTime: 1.75 },
        ]}
      />,
    );

    expect(screen.getAllByText("unknown")).toHaveLength(2);
    expect(screen.getByText("1.75 mins")).toBeInTheDocument();
    expect(screen.queryByText("0 mins")).not.toBeInTheDocument();
  });
});

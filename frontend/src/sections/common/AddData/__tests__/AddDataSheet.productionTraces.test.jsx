import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { unwrapTextEnvelope } from "../mappingModel";
import ImportItemPreview from "../ImportItemPreview";

const theme = createTheme();

describe("Production traces dataset import helpers", () => {
  it("unwraps single-key text envelopes while preserving structured objects", () => {
    expect(unwrapTextEnvelope({ input: "Calculate total revenue" })).toBe(
      "Calculate total revenue",
    );
    expect(unwrapTextEnvelope({ prompt: "Summarize this" })).toBe(
      "Summarize this",
    );
    const structured = { input: "hello", locale: "en-US" };
    expect(unwrapTextEnvelope(structured)).toEqual(structured);
  });

  it("shows session_id and unwrapped input text in ImportItemPreview", () => {
    render(
      <ThemeProvider theme={theme}>
        <ImportItemPreview
          displayKind="row"
          item={{
            source: { session_id: "sess-prod-42" },
            cells: { input: { input: "Calculate total revenue" } },
          }}
        />
      </ThemeProvider>,
    );
    expect(screen.getByTestId("import-preview-source-id")).toHaveTextContent(
      "Session: sess-prod-42",
    );
    expect(screen.getByText("Calculate total revenue")).toBeInTheDocument();
  });
});

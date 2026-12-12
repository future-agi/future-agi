import React from "react";
import { describe, expect, it } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { renderMcp } from "../testing/renderMcp";
import ToolCallResult from "./ToolCallResult";

// The recorded call view and its raw disclosure withhold a result whose
// table or equals line names a credential, as they do a "Credential:" line.
const reply = (text) => ({ content: [{ type: "text", text }] });

describe("tool-call result hides credential table cells and equals lines", () => {
  for (const [form, text] of [
    ["an equals line", "Account\nCredential = walk-not-shown-e\nRegion: us"],
    [
      "a markdown header cell",
      "| Region | API key |\n|---|---|\n| us | walk-not-shown-e |",
    ],
    [
      "an HTML name cell",
      "<table><tr><td>Token</td><td>walk-not-shown-e</td></tr></table>",
    ],
  ]) {
    it(`withholds ${form} in the result and the raw result`, () => {
      renderMcp(<ToolCallResult tool="get_account" result={reply(text)} />);
      fireEvent.click(screen.getByRole("button", { name: "Show raw result" }));
      expect(document.body.textContent).not.toContain("walk-not-shown-e");
      expect(
        screen.getAllByText(/Result text omitted: contains a sensitive field/)
          .length,
      ).toBeGreaterThan(0);
    });
  }
});

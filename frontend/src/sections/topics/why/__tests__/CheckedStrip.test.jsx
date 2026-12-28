import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import CheckedStrip from "../CheckedStrip";
import { chipName, originText, stripSources } from "../whyApi";

const theme = createTheme({ palette: palette("light") });

// The prompt was the cause; the model and the agent's releases have no data
// source.
const SOURCES = stripSources({
  sources: [
    { source: "prompt", state: "cause", word: "Prompt v2.4" },
    { source: "tool", state: "not_it", word: "No change" },
    { source: "kb", state: "no_change", word: "No change" },
    { source: "gateway", state: "no_change", word: "No change" },
    { source: "eval", state: "no_change", word: "No change" },
    { source: "traffic", state: "no_change", word: "No change" },
    { source: "model", state: "not_connected", word: "" },
    { source: "agent", state: "not_connected", word: "" },
  ],
});

function renderStrip(props = {}) {
  return render(
    <ThemeProvider theme={theme}>
      <CheckedStrip sources={SOURCES} worse {...props} />
    </ThemeProvider>,
  );
}

const chipOf = (lane) =>
  within(screen.getByRole("list", { name: "Sources checked" }))
    .getAllByRole("button")
    .find((chip) => chip.getAttribute("data-lane") === lane);

describe("The Checked strip's not-connected chips", () => {
  it("end each not-connected chip with Connect, and no other chip", () => {
    renderStrip();
    expect(chipOf("model")).toHaveTextContent("ModelConnect");
    expect(chipOf("agent")).toHaveTextContent("AgentConnect");
    expect(chipOf("prompt")).toHaveTextContent("Prompt");
    expect(chipOf("prompt")).not.toHaveTextContent("Connect");
    expect(chipOf("kb")).not.toHaveTextContent("Connect");
    expect(screen.getAllByTestId("why-connect-word")).toHaveLength(2);
    // The chips say it, so the group has no word in front.
    const labels = screen
      .getAllByTestId("why-group-label")
      .map((label) => label.textContent);
    expect(labels).toEqual(["Cause", "Not it"]);
  });

  it("puts a change it found under Possible, a source it could not read under Not checked", () => {
    const id = "model:openai/gpt-5:20261216T0100";
    const sources = stripSources({
      sources: [
        { source: "traffic", state: "no_change", word: "No change" },
        {
          source: "tool",
          state: "not_tested",
          word: "Could not be read for this window",
        },
        {
          source: "model",
          state: "not_tested",
          word: "gpt-4 → gpt-5, Dec 16, not checked",
          event_id: id,
        },
      ],
    });
    // Its own words say no more that it was not looked at.
    expect(sources[0]).toMatchObject({
      lane: "model",
      word: "gpt-4 → gpt-5, Dec 16",
    });
    renderStrip({ sources: sources.slice(0, 3) });
    const labels = screen
      .getAllByTestId("why-group-label")
      .map((label) => label.textContent);
    expect(labels).toEqual(["Possible", "Not checked"]);
    expect(chipOf("model")).toHaveAccessibleName("Model & provider, Possible");
    expect(chipOf("tool")).toHaveAccessibleName(/, Not checked$/);
    // The next group has no word of its own, and starts after a rule.
    const group = chipOf("traffic").closest("[role='listitem']").parentElement;
    expect(group).toHaveStyle({ borderLeftWidth: "1px" });
  });

  it("opens the lane's popover from the chip", () => {
    const onOpen = vi.fn();
    renderStrip({ onOpen });
    fireEvent.click(chipOf("model"));
    expect(onOpen).toHaveBeenCalledWith(
      expect.objectContaining({ lane: "model", state: "not_connected" }),
      chipOf("model"),
    );
  });

  it("names a voice project's model chip for its speech models too", () => {
    const { unmount } = renderStrip();
    expect(chipOf("model")).toHaveAccessibleName(
      "Model & provider, Not connected",
    );
    unmount();
    renderStrip({ voice: true });
    expect(chipOf("model")).toHaveAccessibleName(
      "Models & speech, Not connected",
    );
    // Other lanes keep their names.
    expect(chipOf("agent")).toHaveAccessibleName(
      "Agent versions, Not connected",
    );
  });

  it("says a release CI sent was sent from CI, and one marked by hand so", () => {
    const release = (sent) => ({
      kind: "agent",
      origin: "from release markers",
      ...(sent ? { sent } : {}),
    });
    expect(originText(release("api"))).toBe("sent from CI");
    expect(originText(release("ui"))).toBe("from marked changes");
    // A snapshot saved before it said how keeps its words.
    expect(originText(release())).toBe("from release markers");
    expect(originText({ kind: "prompt", origin: "from Prompts" })).toBe(
      "from Prompts",
    );
    expect(originText(null)).toBe("");
  });

  it("names chips the same way outside a voice project", () => {
    // The lane's name starts with the word the chip shows, so it is the name.
    expect(chipName("model", "not_it")).toBe("Model & provider, Not it");
    expect(chipName("model", "not_it", true)).toBe("Models & speech, Not it");
    expect(chipName("prompt", "cause", true)).toBe("Prompts, Cause");
  });
});

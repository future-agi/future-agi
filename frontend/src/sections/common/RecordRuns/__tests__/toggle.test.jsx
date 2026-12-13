/* eslint-disable react/prop-types */
// Recording is a form choice, without any automatic deletion promise.
import React from "react";
import { describe, expect, it } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { useForm, useWatch } from "react-hook-form";
import { palette } from "src/theme/palette";
import RecordToggle from "../RecordToggle";
import {
  NOT_RECORDED_HELP,
  NOT_RECORDED_SUMMARY,
  RECORD_HELP,
  notRecordedRowText,
  recordFieldsOf,
} from "../recordModel";

const LINE =
  "Turn off to keep runs off the leaderboard. You can record them later.";
const DELETION = /deleted|24 hours|hours after/i;

const Harness = ({ defaultValues }) => {
  const { control, setValue } = useForm({ defaultValues });
  const record = useWatch({ control, name: "record" });
  return (
    <RecordToggle
      checked={record !== false}
      onChange={(value) => setValue("record", value)}
    />
  );
};

const ui = (defaultValues) => (
  <ThemeProvider theme={createTheme({ palette: palette("light") })}>
    <Harness defaultValues={defaultValues} />
  </ThemeProvider>
);

describe.each([
  ["no record value", {}],
  ["a stale record: false", { record: false }],
  ["record: true", { record: true }],
])("Record on the leaderboard, form with %s", (_label, defaultValues) => {
  it("shows the saved choice and lets it change in either direction", () => {
    render(ui(defaultValues));
    const sw = screen.getByTestId("review-record-switch");
    expect(sw.checked).toBe(defaultValues.record !== false);
    expect(sw).toBeEnabled();
    fireEvent.click(sw);
    expect(sw.checked).toBe(defaultValues.record === false);
    fireEvent.click(sw);
    expect(sw.checked).toBe(defaultValues.record !== false);
    expect(screen.getByText("Record on the leaderboard")).toBeInTheDocument();
    expect(screen.getByTestId("review-record")).toBeVisible();
  });

  it("explains that a run can be recorded later", () => {
    render(ui(defaultValues));
    const line = screen.getByText(LINE);
    expect(screen.getByTestId("review-record-switch")).toHaveAttribute(
      "aria-describedby",
      line.id,
    );
  });

  it("says nothing about deleting the run", () => {
    render(ui(defaultValues));
    expect(screen.getByTestId("review-record").textContent).not.toMatch(
      DELETION,
    );
  });
});

describe("Record copy", () => {
  it("the switch explains the persisted visibility choice", () => {
    expect(RECORD_HELP).toBe(LINE);
  });

  it("no record text claims a deletion", () => {
    const start = new Date(2026, 9, 23, 14, 5).getTime();
    const run = {
      run_id: "r9a",
      label: "#9A",
      name: "Scratch",
      ...recordFieldsOf({ record: false }, start),
    };
    [
      RECORD_HELP,
      NOT_RECORDED_HELP,
      NOT_RECORDED_SUMMARY,
      notRecordedRowText(run, start + 60000),
    ].forEach((text) => expect(text).not.toMatch(DELETION));
    expect(notRecordedRowText(run, start + 60000)).toBe("#9A · Scratch");
  });
});

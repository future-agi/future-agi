// The Schema drawer's Transformations part is on for the real server: the
// schema save stores the list, so every control works and nothing is held.
import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { setRealBackendForTests } from "src/sections/develop/realBackendCaps";
import TransformsSection from "../TransformsSection";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const COLUMNS = [{ id: "col-messages", name: "messages" }];
const SCHEMA = {
  enforce: "off",
  transforms: [{ column: "messages", kind: "trim_whitespace" }],
};

const mount = ({ rows = [], valueOf = () => null } = {}) => {
  const onSave = vi.fn();
  const onApply = vi.fn();
  render(
    <TransformsSection
      columns={COLUMNS}
      rows={rows}
      valueOf={valueOf}
      schema={SCHEMA}
      saving={false}
      onSave={onSave}
      onApply={onApply}
    />,
  );
  return { onSave, onApply };
};

afterEach(() => {
  cleanup();
  setRealBackendForTests(null);
});

describe("Transformations on the real server", () => {
  it("shows no release line and leaves the controls enabled", () => {
    setRealBackendForTests(true);
    mount();

    expect(screen.getByText("Transformations")).toBeVisible();
    expect(screen.queryByText("Not available in this release")).toBeNull();
    expect(
      screen.getByRole("button", {
        name: "Remove Trim whitespace on messages",
      }),
    ).toBeEnabled();
    for (const name of ["Transformation column", "Transformation"]) {
      expect(screen.getByRole("combobox", { name })).not.toHaveAttribute(
        "aria-disabled",
        "true",
      );
    }
  });

  it("saves the list without the removed transformation", () => {
    setRealBackendForTests(true);
    const { onSave } = mount();

    fireEvent.click(
      screen.getByRole("button", {
        name: "Remove Trim whitespace on messages",
      }),
    );
    expect(onSave).toHaveBeenCalledWith([]);
  });

  it("applies the transformation to the loaded rows as pending changes", () => {
    setRealBackendForTests(true);
    const { onApply } = mount({
      rows: [{ row_id: "row-1" }],
      valueOf: () => "  padded  ",
    });

    const apply = screen.getByTestId("schema-transform-apply");
    expect(apply).toBeEnabled();
    fireEvent.click(apply);
    expect(onApply).toHaveBeenCalledWith([
      {
        op: "update_cell",
        row_id: "row-1",
        column_id: "col-messages",
        value: "padded",
        before: "  padded  ",
      },
    ]);
  });

  it("keeps Remove working in the prototype", () => {
    setRealBackendForTests(false);
    const { onSave } = mount();

    fireEvent.click(
      screen.getByRole("button", {
        name: "Remove Trim whitespace on messages",
      }),
    );
    expect(onSave).toHaveBeenCalledWith([]);
  });
});

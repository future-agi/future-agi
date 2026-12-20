import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import DuplicateTaskDialog from "../DuplicateTaskDialog";

const note =
  "The saved webhook URL is not copied. Add it on the new task to send results.";

describe("duplicate task dialog webhook note", () => {
  it("tells the user a saved webhook URL is not copied", () => {
    render(
      <DuplicateTaskDialog
        open
        onClose={vi.fn()}
        onSubmit={vi.fn()}
        defaultName="Quality-duplicate"
        note={note}
      />,
    );
    expect(screen.getByText(note)).toBeTruthy();
  });

  it("shows no note for a task without a saved webhook", () => {
    render(
      <DuplicateTaskDialog
        open
        onClose={vi.fn()}
        onSubmit={vi.fn()}
        defaultName="Quality-duplicate"
      />,
    );
    expect(screen.queryByText(/webhook/i)).toBeNull();
  });
});

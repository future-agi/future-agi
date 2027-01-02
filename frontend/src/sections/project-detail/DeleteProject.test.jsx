import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { render } from "src/utils/test-utils";
import DeleteProject from "./DeleteProject";

const renderDialog = (props) =>
  render(
    <DeleteProject
      open
      onClose={vi.fn()}
      onSuccess={vi.fn()}
      projectId="project-1"
      projectType="observe"
      {...props}
    />,
  );

describe("DeleteProject", () => {
  it("names the project and says what is removed now and what later", () => {
    renderDialog({ projectName: "Checkout bot" });

    expect(
      screen.getByText(
        'Are you sure you want to delete project "Checkout bot"?',
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "The project and its settings are removed right away. Cleanup of its traces, spans, evaluations, and scores continues in the background.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/permanently/i)).not.toBeInTheDocument();
  });

  it("asks about this project while the name is not loaded", () => {
    renderDialog({ projectName: undefined });

    expect(
      screen.getByText("Are you sure you want to delete this project?"),
    ).toBeInTheDocument();
  });
});

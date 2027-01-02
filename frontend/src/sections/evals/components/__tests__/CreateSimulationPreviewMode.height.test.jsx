import React from "react";
import { expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import CreateSimulationPreviewMode from "../CreateSimulationPreviewMode";

vi.mock("src/components/iconify", () => ({ default: () => null }));

it("leaves the parameters below it in sight", () => {
  const { container } = render(
    <CreateSimulationPreviewMode
      variables={["input"]}
      previewData={{ sim_call_type: "text", simulation_name: "Refund calls" }}
    />,
  );
  expect(screen.getByText(/the simulation hasn.t run yet/)).toBeInTheDocument();
  // They follow this box in one scroll area: a box as high as that area
  // pushes them below the visible part.
  expect(container.firstChild).toHaveStyle({ flexDirection: "column" });
  expect(container.firstChild).not.toHaveStyle({ height: "100%" });
});

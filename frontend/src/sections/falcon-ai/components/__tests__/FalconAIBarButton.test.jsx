import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import FalconAIBarButton from "../FalconAIBarButton";

vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: () => ({ allowed: true }),
}));

describe("FalconAIBarButton", () => {
  it("announces Falcon AI's key, not the command palette's", () => {
    render(
      <MemoryRouter initialEntries={["/dashboard/projects"]}>
        <FalconAIBarButton />
      </MemoryRouter>,
    );
    expect(screen.getByRole("button", { name: "Falcon AI" })).toHaveAttribute(
      "aria-keyshortcuts",
      "Meta+I Control+I",
    );
  });
});

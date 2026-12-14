import React from "react";
import PropTypes from "prop-types";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

const mocks = vi.hoisted(() => ({
  useFeatureAllowed: vi.fn(),
}));

vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: mocks.useFeatureAllowed,
}));

vi.mock("src/components/tooltip", () => {
  const Tooltip = ({ children }) => <>{children}</>;
  Tooltip.propTypes = { children: PropTypes.node };
  return { default: Tooltip };
});

vi.mock("src/components/falcon-icon", () => ({
  default: () => <span data-testid="falcon-icon" />,
}));

vi.mock("../../store/useFalconStore", () => ({
  default: (selector) =>
    selector({ isSidebarOpen: false, toggleSidebar: vi.fn() }),
}));

import FalconAIFab from "../FalconAIFab";

function renderFab(path = "/dashboard/home") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <FalconAIFab />
    </MemoryRouter>,
  );
}

describe("FalconAIFab", () => {
  beforeEach(() => {
    mocks.useFeatureAllowed.mockReset();
  });

  it("renders nothing when falcon_ai is not allowed", () => {
    mocks.useFeatureAllowed.mockReturnValue({ allowed: false });
    renderFab();
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.queryByTestId("falcon-icon")).toBeNull();
    expect(mocks.useFeatureAllowed).toHaveBeenCalledWith("falcon_ai");
  });

  it("renders the launcher when falcon_ai is allowed", () => {
    mocks.useFeatureAllowed.mockReturnValue({ allowed: true });
    renderFab();
    expect(screen.getByRole("button")).toBeTruthy();
    expect(screen.getByTestId("falcon-icon")).toBeTruthy();
  });
});

import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { useDrawerCovered } from "src/hooks/use-drawer-stack";
import FalconAIFab from "../FalconAIFab";

const { toggleSidebarMock, navigateMock } = vi.hoisted(() => ({
  toggleSidebarMock: vi.fn(),
  navigateMock: vi.fn(),
}));

vi.mock("react-router-dom", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useLocation: () => ({ pathname: "/dashboard/environments" }),
    useNavigate: () => navigateMock,
  };
});

vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: () => ({ allowed: true }),
}));

vi.mock("../../store/useFalconStore", () => ({
  default: (selector) =>
    selector({
      isSidebarOpen: false,
      toggleSidebar: toggleSidebarMock,
    }),
}));

function DrawerHarness({ open }) {
  useDrawerCovered(open);
  return <FalconAIFab />;
}

DrawerHarness.propTypes = {
  open: PropTypes.bool,
};

describe("FalconAIFab", () => {
  beforeEach(() => {
    toggleSidebarMock.mockReset();
    navigateMock.mockReset();
  });

  it("hides the floating button while a right-side drawer is open and restores it on close", () => {
    const { rerender } = render(<DrawerHarness open={false} />);
    expect(screen.getByRole("button")).toBeInTheDocument();

    rerender(<DrawerHarness open />);
    expect(screen.queryByRole("button")).toBeNull();

    // Global Cmd+K shortcut remains mounted even while the floating button is hidden.
    fireEvent.keyDown(window, { key: "k", metaKey: true });
    expect(toggleSidebarMock).toHaveBeenCalledTimes(1);

    rerender(<DrawerHarness open={false} />);
    expect(screen.getByRole("button")).toBeInTheDocument();
  });
});

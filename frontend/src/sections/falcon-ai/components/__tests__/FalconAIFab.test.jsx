import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { useDrawerCovered } from "src/hooks/use-drawer-stack";
import FalconAIFab from "../FalconAIFab";

const { toggleSidebarMock, navigateMock, useFeatureAllowedMock } = vi.hoisted(
  () => ({
    toggleSidebarMock: vi.fn(),
    navigateMock: vi.fn(),
    useFeatureAllowedMock: vi.fn(),
  }),
);

vi.mock("react-router-dom", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useLocation: () => ({ pathname: "/dashboard/environments" }),
    useNavigate: () => navigateMock,
  };
});

vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: useFeatureAllowedMock,
}));

vi.mock("src/components/falcon-icon", () => ({
  default: () => <span data-testid="falcon-icon" />,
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
    useFeatureAllowedMock.mockReset();
    useFeatureAllowedMock.mockReturnValue({ allowed: true });
  });

  it("renders nothing when falcon_ai is not allowed", () => {
    useFeatureAllowedMock.mockReturnValue({ allowed: false });
    render(<FalconAIFab />);
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.queryByTestId("falcon-icon")).toBeNull();
    expect(useFeatureAllowedMock).toHaveBeenCalledWith("falcon_ai");
  });

  it("renders the launcher when falcon_ai is allowed", () => {
    render(<FalconAIFab />);
    expect(screen.getByRole("button")).toBeInTheDocument();
    expect(screen.getByTestId("falcon-icon")).toBeInTheDocument();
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

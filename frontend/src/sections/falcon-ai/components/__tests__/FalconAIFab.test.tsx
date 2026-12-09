import { describe, expect, it, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { useDrawerCovered } from "src/hooks/use-drawer-stack";
import FalconAIFab from "../FalconAIFab";

const toggleSidebar = vi.fn();

vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useFeatureAllowed: () => ({ allowed: true, isLoading: false }),
}));

vi.mock("../../store/useFalconStore", () => ({
  default: (
    selector: (s: {
      isSidebarOpen: boolean;
      toggleSidebar: () => void;
    }) => unknown,
  ) => selector({ isSidebarOpen: false, toggleSidebar }),
}));

function DrawerHarness({ open }: { open: boolean }) {
  useDrawerCovered(open);
  return <FalconAIFab />;
}

describe("FalconAIFab", () => {
  beforeEach(() => {
    toggleSidebar.mockClear();
  });

  it("renders the FAB above bottom footer bars when no drawer or dialog is open", () => {
    render(<DrawerHarness open={false} />);
    const fab = screen.getByRole("button", { name: "Open Falcon AI chat" });
    expect(fab).toBeInTheDocument();
    const styles = window.getComputedStyle(fab);
    expect(styles.bottom).toBe("72px");
    expect(styles.zIndex).toBe("100");
  });

  it("hides the FAB whenever a right-hand SideDrawer is open while keeping Cmd+K active", () => {
    const { rerender } = render(<DrawerHarness open />);
    expect(
      screen.queryByRole("button", { name: "Open Falcon AI chat" }),
    ).toBeNull();

    // Cmd+K still opens Falcon AI even when the floating button is retracted.
    fireEvent.keyDown(window, { key: "k", metaKey: true });
    expect(toggleSidebar).toHaveBeenCalledTimes(1);

    rerender(<DrawerHarness open={false} />);
    expect(
      screen.getByRole("button", { name: "Open Falcon AI chat" }),
    ).toBeInTheDocument();
  });

  it("hides the FAB when a visible MUI Dialog or right-anchored Drawer mounts in the DOM", async () => {
    render(<DrawerHarness open={false} />);
    expect(
      screen.getByRole("button", { name: "Open Falcon AI chat" }),
    ).toBeInTheDocument();

    const dialog = document.createElement("div");
    dialog.className = "MuiDialog-root";
    document.body.appendChild(dialog);
    try {
      await waitFor(() =>
        expect(
          screen.queryByRole("button", { name: "Open Falcon AI chat" }),
        ).toBeNull(),
      );
    } finally {
      dialog.remove();
    }

    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Open Falcon AI chat" }),
      ).toBeInTheDocument(),
    );
  });
});

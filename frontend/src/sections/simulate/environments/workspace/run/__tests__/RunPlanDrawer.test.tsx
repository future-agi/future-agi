import { useRef, useState, type ComponentType, type ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";
import { Modal } from "@mui/material";
import userEvent from "@testing-library/user-event";
import SideDrawer from "src/components/side-drawer";
import { act, render, screen, waitFor } from "src/utils/test-utils";
import RunPlanDrawer from "../RunPlanDrawer";

type DrawerProps = {
  open: boolean;
  request?: number;
  collapsed?: boolean;
  heading?: string;
  title?: string;
  subtitle?: string;
  onClose: () => void;
  footer: (close: () => void) => ReactNode;
  children: (close: () => void) => ReactNode;
};

type SideDrawerProps = {
  open: boolean;
  onClose: () => void;
  children: ReactNode;
};

const TypedRunPlanDrawer =
  RunPlanDrawer as unknown as ComponentType<DrawerProps>;
const TypedSideDrawer = SideDrawer as unknown as ComponentType<SideDrawerProps>;

function StackedDrawerHarness({
  onClose,
  leakFocusOnClose = false,
}: {
  onClose: () => void;
  leakFocusOnClose?: boolean;
}) {
  const [drawerOpen, setDrawerOpen] = useState(false);
  const searchRef = useRef<HTMLInputElement>(null);

  return (
    <>
      <input ref={searchRef} aria-label="Search scenarios" />
      <p>Background text</p>
      <TypedRunPlanDrawer
        open
        request={1}
        heading="Run plan"
        onClose={onClose}
        footer={(close) => (
          <button type="button" onClick={close}>
            Cancel
          </button>
        )}
      >
        {() => (
          <>
            <button type="button" onClick={() => setDrawerOpen(true)}>
              Add evaluation
            </button>
            {drawerOpen && (
              <TypedSideDrawer
                open
                onClose={() => {
                  setDrawerOpen(false);
                  if (leakFocusOnClose) searchRef.current?.focus();
                }}
              >
                <button type="button">Pick evaluation</button>
              </TypedSideDrawer>
            )}
          </>
        )}
      </TypedRunPlanDrawer>
    </>
  );
}

function StackedModalHarness({ onClose }: { onClose: () => void }) {
  const [modalOpen, setModalOpen] = useState(false);

  return (
    <>
      <input aria-label="Search scenarios" />
      <p>Background text</p>
      <TypedRunPlanDrawer
        open
        request={1}
        heading="Run plan"
        onClose={onClose}
        footer={(close) => (
          <button type="button" onClick={close}>
            Cancel
          </button>
        )}
      >
        {() => (
          <>
            <button type="button" onClick={() => setModalOpen(true)}>
              Open modal
            </button>
            <Modal
              open={modalOpen}
              disableRestoreFocus
              onClose={() => setModalOpen(false)}
            >
              <div role="dialog" aria-label="Stacked modal" tabIndex={-1}>
                <button type="button">Inside modal</button>
              </div>
            </Modal>
          </>
        )}
      </TypedRunPlanDrawer>
    </>
  );
}

function PageDrawerHarness({ onClose }: { onClose: () => void }) {
  const [drawerOpen, setDrawerOpen] = useState(false);
  const openerRef = useRef<HTMLButtonElement>(null);

  return (
    <>
      <button ref={openerRef} type="button" onClick={() => setDrawerOpen(true)}>
        Open details
      </button>
      {drawerOpen && (
        <TypedSideDrawer
          open
          onClose={() => {
            setDrawerOpen(false);
            openerRef.current?.focus();
          }}
        >
          <button type="button">Inside details</button>
        </TypedSideDrawer>
      )}
      <TypedRunPlanDrawer
        open
        request={1}
        heading="Run plan"
        onClose={onClose}
        footer={() => null}
      >
        {() => <p>Plan body</p>}
      </TypedRunPlanDrawer>
    </>
  );
}

function PlanBesideChat({
  collapsed,
  request = 1,
}: {
  collapsed: boolean;
  request?: number;
}) {
  return (
    <>
      <textarea aria-label="Message the builder" />
      <button type="button">Run</button>
      <TypedRunPlanDrawer
        open
        request={request}
        collapsed={collapsed}
        heading="Run plan"
        onClose={vi.fn()}
        footer={() => null}
      >
        {() => <p>Plan body</p>}
      </TypedRunPlanDrawer>
    </>
  );
}

const nextFrame = () =>
  act(
    () =>
      new Promise<void>((resolve) => {
        requestAnimationFrame(() => resolve());
      }),
  );

describe("RunPlanDrawer", () => {
  it("closes on second Escape after closing a stacked drawer even when focus leaks behind the drawer", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    render(<StackedDrawerHarness onClose={onClose} leakFocusOnClose />);

    await waitFor(() =>
      expect(screen.getByRole("complementary")).toContainElement(
        document.activeElement as HTMLElement,
      ),
    );

    await user.click(screen.getByRole("button", { name: "Add evaluation" }));
    await user.click(screen.getByRole("button", { name: "Pick evaluation" }));

    await user.keyboard("{Escape}");
    expect(
      screen.queryByRole("button", { name: "Pick evaluation" }),
    ).toBeNull();
    await waitFor(() =>
      expect(screen.getByRole("complementary")).toContainElement(
        document.activeElement as HTMLElement,
      ),
    );
    expect(onClose).not.toHaveBeenCalled();

    await user.keyboard("{Escape}");
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
  });

  it("closes on second Escape after closing a stacked modal that drops focus to document.body", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    render(<StackedModalHarness onClose={onClose} />);

    await waitFor(() =>
      expect(screen.getByRole("complementary")).toContainElement(
        document.activeElement as HTMLElement,
      ),
    );

    await user.click(screen.getByRole("button", { name: "Open modal" }));
    await user.click(screen.getByRole("button", { name: "Inside modal" }));

    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog", { name: "Stacked modal" })).toBeNull();
    expect(document.activeElement).toBe(document.body);
    expect(screen.getByRole("button", { name: "Open modal" })).toBeVisible();
    expect(onClose).not.toHaveBeenCalled();

    await user.keyboard("{Escape}");
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
  });

  it("leaves the cursor in the chat when the plan unfolds while someone is typing there", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<PlanBesideChat collapsed />);
    await nextFrame();
    const chat = screen.getByLabelText("Message the builder");
    await user.type(chat, "Add a");

    rerender(<PlanBesideChat collapsed={false} />);
    await nextFrame();
    expect(screen.getByText("Plan body")).toBeVisible();
    await user.keyboard(" refund case");

    expect(chat).toHaveFocus();
    expect(chat).toHaveValue("Add a refund case");
  });

  it("moves focus into the plan when it is asked for again from the page", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<PlanBesideChat collapsed />);
    await nextFrame();
    await user.click(screen.getByRole("button", { name: "Run" }));

    rerender(<PlanBesideChat collapsed={false} request={2} />);
    await nextFrame();

    expect(screen.getByRole("complementary")).toContainElement(
      document.activeElement as HTMLElement,
    );
  });

  it("leaves focus on the page and stays open after a drawer opened from the page closes", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    render(<PageDrawerHarness onClose={onClose} />);
    await nextFrame();
    const opener = screen.getByRole("button", { name: "Open details" });

    await user.click(opener);
    await user.click(screen.getByRole("button", { name: "Inside details" }));
    await user.keyboard("{Escape}");
    await nextFrame();
    expect(screen.queryByRole("button", { name: "Inside details" })).toBeNull();
    expect(opener).toHaveFocus();

    await user.keyboard("{Escape}");
    expect(screen.getByText("Plan body")).toBeVisible();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("still ignores Escape after clicking outside on the background page", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    render(<StackedModalHarness onClose={onClose} />);

    await waitFor(() =>
      expect(screen.getByRole("complementary")).toContainElement(
        document.activeElement as HTMLElement,
      ),
    );

    await user.click(screen.getByLabelText("Search scenarios"));
    await user.keyboard("{Escape}");
    await user.click(screen.getByText("Background text"));
    await user.keyboard("{Escape}");

    expect(screen.getByRole("button", { name: "Open modal" })).toBeVisible();
    expect(onClose).not.toHaveBeenCalled();
  });
});

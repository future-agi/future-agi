import { beforeEach, describe, it, expect, vi } from "vitest";
import { Drawer } from "@mui/material";
import { fireEvent, screen } from "@testing-library/react";
import { render, userEvent } from "src/utils/test-utils";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import VoiceDrawerHeader from "../VoiceDrawerHeader";

const renderHeader = (props = {}) =>
  render(
    <VoiceDrawerHeader
      callId="call-123"
      onClose={vi.fn()}
      onPrev={vi.fn()}
      onNext={vi.fn()}
      hasPrev
      hasNext
      {...props}
    />,
  );

describe("VoiceDrawerHeader keyboard nav", () => {
  it("ArrowDown calls onNext when hasNext", () => {
    const onNext = vi.fn();
    renderHeader({ onNext });
    fireEvent.keyDown(document, { key: "ArrowDown" });
    expect(onNext).toHaveBeenCalledTimes(1);
  });

  it("ArrowUp calls onPrev when hasPrev", () => {
    const onPrev = vi.fn();
    renderHeader({ onPrev });
    fireEvent.keyDown(document, { key: "ArrowUp" });
    expect(onPrev).toHaveBeenCalledTimes(1);
  });

  it("ArrowDown does nothing when hasNext is false", () => {
    const onNext = vi.fn();
    renderHeader({ onNext, hasNext: false });
    fireEvent.keyDown(document, { key: "ArrowDown" });
    expect(onNext).not.toHaveBeenCalled();
  });

  it("ArrowUp does nothing when hasPrev is false", () => {
    const onPrev = vi.fn();
    renderHeader({ onPrev, hasPrev: false });
    fireEvent.keyDown(document, { key: "ArrowUp" });
    expect(onPrev).not.toHaveBeenCalled();
  });

  // The annotation sidebar, a menu and the dataset drawer open over the call:
  // their buttons are no inputs, but what was entered belongs to this call.
  it("keeps the call while a drawer or menu is open over it", () => {
    const onNext = vi.fn();
    const onPrev = vi.fn();
    render(
      <Drawer open>
        <VoiceDrawerHeader
          callId="call-123"
          onClose={vi.fn()}
          onPrev={onPrev}
          onNext={onNext}
          hasPrev
          hasNext
        />
        <button type="button">In the call</button>
        <Drawer open>
          <button type="button">4 stars</button>
        </Drawer>
      </Drawer>,
    );
    const rating = screen.getByText("4 stars");
    fireEvent.keyDown(rating, { key: "ArrowDown" });
    fireEvent.keyDown(rating, { key: "ArrowUp" });
    expect(onNext).not.toHaveBeenCalled();
    expect(onPrev).not.toHaveBeenCalled();

    fireEvent.keyDown(screen.getByText("In the call"), { key: "ArrowDown" });
    expect(onNext).toHaveBeenCalledTimes(1);
  });

  it("leaves a key another control already used", () => {
    const onNext = vi.fn();
    renderHeader({ onNext });
    const list = document.createElement("div");
    list.addEventListener("keydown", (e) => e.preventDefault());
    document.body.appendChild(list);
    try {
      fireEvent.keyDown(list, { key: "ArrowDown" });
      expect(onNext).not.toHaveBeenCalled();
    } finally {
      document.body.removeChild(list);
    }
  });

  it("ignores arrows when focus is on an INPUT", () => {
    const onNext = vi.fn();
    renderHeader({ onNext });
    const input = document.createElement("input");
    document.body.appendChild(input);
    try {
      input.focus();
      fireEvent.keyDown(input, { key: "ArrowDown" });
      expect(onNext).not.toHaveBeenCalled();
    } finally {
      document.body.removeChild(input);
    }
  });
});

describe("VoiceDrawerHeader share RBAC", () => {
  beforeEach(() => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canCreate: true,
      canEdit: true,
      canRun: true,
    });
  });

  it("enables Share call for Members and invokes onShare", async () => {
    const user = userEvent.setup();
    const onShare = vi.fn();
    renderHeader({ onShare });

    const shareButton = screen.getByRole("button", { name: "Share call" });
    expect(shareButton).toBeEnabled();
    await user.click(shareButton);
    expect(onShare).toHaveBeenCalledTimes(1);
  });

  it("locks Share call with ViewerLock for Viewers and never invokes onShare", async () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canCreate: false,
      canEdit: false,
      canRun: false,
    });
    const user = userEvent.setup();
    const onShare = vi.fn();
    renderHeader({ onShare });

    const shareButton = screen.getByRole("button", { name: "Share call" });
    expect(shareButton).toBeDisabled();
    await user.hover(shareButton.parentElement);
    expect(
      await screen.findByText("You don't have permission to share calls."),
    ).toBeInTheDocument();
    expect(onShare).not.toHaveBeenCalled();
  });

  it("respects explicit canShare=false prop", () => {
    const onShare = vi.fn();
    renderHeader({ onShare, canShare: false });

    expect(screen.getByRole("button", { name: "Share call" })).toBeDisabled();
  });
});

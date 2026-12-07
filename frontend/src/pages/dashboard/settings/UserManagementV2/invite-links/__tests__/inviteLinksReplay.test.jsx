import React from "react";
import { describe, expect, it, vi } from "vitest";

import { render, screen } from "src/utils/test-utils";
import { REPLAY_BLOCK_SELECTOR } from "src/utils/replay-block";
import InviteLinksResult from "../InviteLinksResult";
import { InviteLinkCell } from "../InviteLinkCells";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

// Synthetic invitation link values.
const inviteLink = (n) =>
  `https://app.invalid/auth/jwt/invitation/accept/TVRJek5EVTI/c8x-inv${n}`;

describe("invite links in Session Replay", () => {
  it("marks every invite link row of the result dialog for Replay blocking", () => {
    render(
      <InviteLinksResult
        open
        invites={[
          { email: "one@example.com", inviteLink: inviteLink(1) },
          { email: "two@example.com", inviteLink: inviteLink(2) },
          { email: "three@example.com", inviteLink: "" },
        ]}
        onClose={vi.fn()}
        onInviteMore={vi.fn()}
      />,
    );
    for (const link of [inviteLink(1), inviteLink(2)]) {
      const field = screen.getByDisplayValue(link);
      expect(field.closest(REPLAY_BLOCK_SELECTOR)).not.toBeNull();
    }
    // The address is not a credential and stays recorded.
    expect(
      screen.getByText("one@example.com").closest(REPLAY_BLOCK_SELECTOR),
    ).toBeNull();
  });

  it("marks the invite link shown in the members grid for Replay blocking", () => {
    render(<InviteLinkCell data={{ invite_link: inviteLink(3) }} />);
    expect(
      screen.getByText(inviteLink(3)).closest(REPLAY_BLOCK_SELECTOR),
    ).not.toBeNull();
  });

  it("renders no marked element when there is no invite link", () => {
    const { container } = render(<InviteLinkCell data={{}} />);
    expect(container.querySelector(REPLAY_BLOCK_SELECTOR)).toBeNull();
  });
});

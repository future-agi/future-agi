import React from "react";
import { describe, expect, it, vi } from "vitest";

import { render, screen } from "src/utils/test-utils";
import InviteLinksResult from "../InviteLinksResult";
import { InviteLinkCell } from "../InviteLinkCells";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

// Synthetic invitation links.
const inviteLink = (n) =>
  `https://app.invalid/auth/jwt/invitation/accept/c8x-inv${n}`;

// Session replay records an element with Sentry's block attribute and
// PostHog's block class as a blocked box. Both sit on the same element.
const expectBlocked = (element) => {
  const blocked = element.closest("[data-sentry-block]");
  expect(blocked).not.toBeNull();
  expect(blocked).toHaveClass("ph-no-capture");
};
const expectRecorded = (element) => {
  expect(element.closest("[data-sentry-block], .ph-no-capture")).toBeNull();
};

describe("invite links in session replay", () => {
  it("blocks each invite link in the result dialog and keeps the emails recorded", () => {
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
      expectBlocked(screen.getByDisplayValue(link));
    }
    const emails = ["one@example.com", "two@example.com", "three@example.com"];
    for (const email of emails) {
      expectRecorded(screen.getByText(email));
    }
  });

  it("blocks the invite link in the members grid cell", () => {
    render(<InviteLinkCell data={{ invite_link: inviteLink(3) }} />);
    expectBlocked(screen.getByText(inviteLink(3)));
    // The copy button holds no link value and stays recorded.
    expectRecorded(screen.getByRole("button"));
  });

  it("marks nothing when a member has no invite link", () => {
    const { container } = render(<InviteLinkCell data={{}} />);
    expect(
      container.querySelector("[data-sentry-block], .ph-no-capture"),
    ).toBeNull();
  });
});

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

const BLOCKED = "[data-sentry-block], .ph-no-capture";

// Session replay records an element with Sentry's block attribute and
// PostHog's block class as a blocked box. Both must sit on this element, and
// no element around it may be blocked.
const expectBlocked = (element) => {
  expect(element).toHaveAttribute("data-sentry-block", "");
  expect(element).toHaveClass("ph-no-capture");
  expect(element.parentElement.closest(BLOCKED)).toBeNull();
};
const expectRecorded = (element) => {
  expect(element.closest(BLOCKED)).toBeNull();
};

describe("invite links in session replay", () => {
  it("blocks each invite link field in the result dialog and nothing else", () => {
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
    // The dialog renders in a portal, outside the render container.
    const fields = [inviteLink(1), inviteLink(2)].map((link) =>
      screen.getByDisplayValue(link).closest(".MuiTextField-root"),
    );
    fields.forEach(expectBlocked);
    expect(document.querySelectorAll(BLOCKED)).toHaveLength(2);

    // The Copy buttons beside the fields and the rest of the dialog stay
    // recorded.
    const copyButtons = screen.getAllByRole("button", { name: "Copy" });
    expect(copyButtons).toHaveLength(2);
    copyButtons.forEach(expectRecorded);
    expectRecorded(screen.getByRole("button", { name: "Copy all" }));
    expectRecorded(screen.getByRole("button", { name: "Done" }));
    expectRecorded(screen.getByText("3 invites created"));
    const emails = ["one@example.com", "two@example.com", "three@example.com"];
    for (const email of emails) {
      expectRecorded(screen.getByText(email));
    }
  });

  it("blocks the invite link in the members grid cell and nothing else", () => {
    const { container } = render(
      <InviteLinkCell data={{ invite_link: inviteLink(3) }} />,
    );
    expectBlocked(screen.getByText(inviteLink(3)));
    expect(container.querySelectorAll(BLOCKED)).toHaveLength(1);
    // The copy button holds no link value and stays recorded.
    expectRecorded(screen.getByRole("button"));
  });

  it("marks nothing when a member has no invite link", () => {
    const { container } = render(<InviteLinkCell data={{}} />);
    expect(container.querySelector(BLOCKED)).toBeNull();
  });
});

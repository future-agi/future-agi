import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import OtherPublicLinks from "./OtherPublicLinks";

// A public link a colleague made stays open whatever the caller's own link
// says, so the share dialog names it and lets an admin turn it off.
const mocks = vi.hoisted(() => ({
  useGetSharedLinks: vi.fn(),
  useUpdateSharedLink: vi.fn(),
  mutate: vi.fn(),
  auth: { user: { id: "me" }, effectiveLevel: null },
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/api/shared-links", () => ({
  useGetSharedLinks: mocks.useGetSharedLinks,
  useUpdateSharedLink: mocks.useUpdateSharedLink,
}));
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => mocks.auth }));

const colleagueLink = {
  id: "link-colleague",
  created_by: "colleague",
  created_at: "2026-03-04T10:00:00Z",
  access_type: "public",
  is_active: true,
  token: "tok-1",
};

const renderLinks = (links, props = {}) => {
  mocks.useGetSharedLinks.mockReturnValue({ data: links });
  return render(
    <OtherPublicLinks
      open
      resourceType="dashboard"
      resourceId="dash-1"
      {...props}
    />,
  );
};

let writeText;

beforeEach(() => {
  vi.clearAllMocks();
  mocks.auth.effectiveLevel = 3;
  mocks.useUpdateSharedLink.mockReturnValue({
    mutate: mocks.mutate,
    isPending: false,
  });
  writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText },
  });
});

describe("OtherPublicLinks", () => {
  it("lets an admin turn off a colleague's public link", () => {
    mocks.auth.effectiveLevel = 8;
    renderLinks([colleagueLink]);

    // Everyone's links, not only the caller's own.
    expect(mocks.useGetSharedLinks).toHaveBeenCalledWith("dashboard", "dash-1");
    expect(
      screen.getByText(/Someone else made a public link to this/),
    ).toBeInTheDocument();
    expect(screen.getByText("Made on 04 Mar 2026")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Turn off" }));
    expect(mocks.mutate).not.toHaveBeenCalled();
    const confirm = screen.getByRole("dialog", {
      name: "Turn off this public link?",
    });
    expect(
      within(confirm).getByText(/people invited to it by email will still/),
    ).toBeInTheDocument();
    fireEvent.click(within(confirm).getByRole("button", { name: "Turn off" }));

    // Not a revoke: that would leave its creator unable to share this again.
    expect(mocks.mutate).toHaveBeenCalledWith(
      { id: "link-colleague", access_type: "restricted" },
      expect.anything(),
    );
    mocks.mutate.mock.calls[0][1].onError();
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      expect.stringMatching(/Couldn't turn off the link/),
      { variant: "error" },
    );
  });

  it("tells anyone else whom to ask, and lets them copy the link", async () => {
    renderLinks([colleagueLink]);

    expect(
      screen.getByText(/ask the person who made it or a workspace admin/),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Turn off" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Copy link" }));
    await waitFor(() =>
      expect(writeText).toHaveBeenCalledWith(
        `${window.location.origin}/shared/tok-1`,
      ),
    );
  });

  it("offers no copy of a trace link, whose address the server does not keep", () => {
    renderLinks([{ ...colleagueLink, token: null }]);
    expect(screen.queryByRole("button", { name: "Copy link" })).toBeNull();
  });

  it("shows nothing for the caller's own, restricted, revoked or expired links", () => {
    renderLinks([
      { ...colleagueLink, id: "own", created_by: "me" },
      { ...colleagueLink, id: "restricted", access_type: "restricted" },
      { ...colleagueLink, id: "revoked", is_active: false },
      { ...colleagueLink, id: "expired", expires_at: "2020-01-01T00:00:00Z" },
    ]);
    expect(screen.queryByTestId("other-public-links")).toBeNull();
  });
});

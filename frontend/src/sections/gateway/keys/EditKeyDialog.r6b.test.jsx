/* global process -- the test pins the viewer's time zone */
import React from "react";
import { afterAll, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, userEvent } from "src/utils/test-utils";
import EditKeyDialog from "./EditKeyDialog";
import { timeZoneLabel } from "../logs/explorerFilters";

// A viewer west of UTC, so a UTC reading and a local reading differ.
const zone = vi.hoisted(() => {
  const before = process.env.TZ;
  process.env.TZ = "America/Los_Angeles";
  return { before };
});
afterAll(() => {
  if (zone.before === undefined) delete process.env.TZ;
  else process.env.TZ = zone.before;
});

const state = vi.hoisted(() => ({
  mutate: vi.fn(() => new Promise(() => {})),
  reset: vi.fn(),
}));
vi.mock("./hooks/useApiKeys", () => ({
  useUpdateApiKey: () => ({
    mutateAsync: state.mutate,
    // Stable, as useMutation's reset is: the dialog re-reads the key on it.
    reset: state.reset,
    error: null,
    isError: false,
  }),
}));
vi.mock("./useKeyAccessOptions", () => ({
  useKeyAccessOptions: () => ({ modelOptions: [] }),
}));
vi.mock("./AllowedProvidersField", () => ({ default: () => null }));

const keyData = {
  id: "key-a",
  name: "CI key",
  expiresAt: "2099-06-01T10:20:30.000Z",
};
const show = () =>
  render(
    <EditKeyDialog open onClose={vi.fn()} keyData={keyData} gatewayId="gw" />,
  );
const field = () => screen.getByLabelText("Expiry");
// The gateway's date and time field, typed as MMDDYYYYhhmm and AM/PM.
async function typeExpiry(keys) {
  const user = userEvent.setup();
  await user.click(field());
  await user.keyboard(keys);
}
const save = () =>
  fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

beforeEach(() => {
  state.mutate.mockReset();
});

describe("EditKeyDialog expiry (r6b)", () => {
  it("runs in a zone west of UTC", () => {
    expect(new Date("2099-06-01T10:20:30.000Z").getHours()).toBe(3);
  });

  it("names the viewer's time zone under the field", () => {
    show();
    // The zone and its offset on the expiry's own day (daylight time here).
    expect(
      screen.getByText(
        `Times are in ${timeZoneLabel(new Date(keyData.expiresAt))}.`,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/^Times are in America\/Los_Angeles \(UTC-07:00\)/),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("Expiry (UTC)")).toBeNull();
  });

  it("fills the field with the stored expiry in the viewer's local time", () => {
    show();
    expect(field()).toHaveValue("Jun 01, 2099 03:20 AM");
  });

  it("shows and saves the same local time that was typed", async () => {
    show();
    await typeExpiry("070220991122AM");
    const time = document.querySelector("time");
    expect(time).toHaveTextContent("Jul 2, 2099, 11:22 AM");
    save();
    expect(state.mutate.mock.calls[0][0].expires_at).toBe(
      new Date(2099, 6, 2, 11, 22).toISOString(),
    );
    expect(state.mutate.mock.calls[0][0].expires_at).toBe(
      "2099-07-02T18:22:00.000Z",
    );
  });

  it("clears the expiry with Clear expiry beside the expiry line", () => {
    show();
    const clear = screen.getByRole("button", { name: "Clear expiry" });
    fireEvent.click(clear);
    expect(field()).toHaveValue("");
    expect(screen.getByText("No expiry.")).toBeInTheDocument();
    save();
    expect(state.mutate.mock.calls[0][0]).toHaveProperty("expires_at", null);
  });

  it("says a past expiry is in the past without calling it UTC", async () => {
    show();
    await typeExpiry("010120001200AM");
    expect(screen.getByText("Choose a future expiry.")).toBeInTheDocument();
    expect(screen.queryByText(/in UTC/)).toBeNull();
  });
});

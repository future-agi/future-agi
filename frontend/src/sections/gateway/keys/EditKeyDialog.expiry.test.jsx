import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, userEvent } from "src/utils/test-utils";
import EditKeyDialog from "./EditKeyDialog";

const state = vi.hoisted(() => ({
  mutate: vi.fn(() => new Promise(() => {})),
}));
vi.mock("./hooks/useApiKeys", () => ({
  useUpdateApiKey: () => ({
    mutateAsync: state.mutate,
  }),
}));
vi.mock("./useKeyAccessOptions", () => ({
  useKeyAccessOptions: () => ({ modelOptions: [] }),
}));
vi.mock("./AllowedProvidersField", () => ({ default: () => null }));

// The expiry is the gateway's date and time field: typed as MMDDYYYYhhmm and
// AM/PM, it reads the local wall time back ("Jun 01, 2099 10:20 AM").
async function typeExpiry(keys) {
  const user = userEvent.setup();
  const field = screen.getByLabelText("Expiry");
  await user.click(field);
  await user.keyboard(keys);
}

const keyData = {
  id: "key-a",
  name: "CI key",
  expiresAt: "2099-06-01T10:20:30.000Z",
};
const show = (key = keyData) =>
  render(
    <EditKeyDialog open onClose={vi.fn()} keyData={key} gatewayId="default" />,
  );
const save = () =>
  fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

beforeEach(() => {
  state.mutate.mockReset();
});

describe("R3-KEYS-ONBOARDING-08 expiry editing", () => {
  it("hydrates an explicit UTC field but omits expiry from unrelated edits", () => {
    show();
    // The field keeps the stored instant to the minute.
    expect(document.querySelector("time")).toHaveAttribute(
      "datetime",
      "2099-06-01T10:20:00.000Z",
    );
    fireEvent.change(screen.getByRole("textbox", { name: /Name/ }), {
      target: { value: "Renamed key" },
    });
    save();
    expect(state.mutate.mock.calls[0][0]).not.toHaveProperty("expires_at");
  });

  it("submits the previewed instant, with no browser timezone conversion", async () => {
    show();
    await typeExpiry("070220991122AM");
    const instant = new Date(2099, 6, 2, 11, 22).toISOString();
    expect(document.querySelector("time")).toHaveAttribute("datetime", instant);
    save();
    expect(state.mutate.mock.calls[0][0].expires_at).toBe(instant);
  });

  it("says when a changed expiry takes effect, and nothing while it is unchanged", () => {
    show();
    const note = "The gateway applies a changed expiry within about a minute.";
    expect(screen.queryByText(note)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Clear expiry" }));
    expect(screen.getByText(note)).toBeInTheDocument();
  });

  it("clears expiry only after an intentional clear action", () => {
    show();
    fireEvent.click(screen.getByRole("button", { name: "Clear expiry" }));
    expect(screen.getByLabelText("Expiry")).toHaveValue("");
    save();
    expect(state.mutate.mock.calls[0][0]).toHaveProperty("expires_at", null);
  });

  it("blocks a changed expiry in the past but allows an untouched stored past expiry", async () => {
    const { unmount } = show({ ...keyData, expiresAt: "2000-01-01T00:00:00Z" });
    save();
    expect(state.mutate.mock.calls[0][0]).not.toHaveProperty("expires_at");
    unmount();
    state.mutate.mockReset();
    show();
    await typeExpiry("010120001200AM");
    expect(screen.getByText("Choose a future expiry.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
    save();
    expect(state.mutate).not.toHaveBeenCalled();
  });

  it("does not treat an incomplete datetime input as an instruction to remove expiry", async () => {
    show();
    await typeExpiry("{Control>}a{/Control}{Backspace}");
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
    expect(
      screen.getByText("Enter a valid expiry or choose Clear expiry."),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Clear expiry" }));
    save();
    expect(state.mutate.mock.calls[0][0]).toHaveProperty("expires_at", null);
  });

  it("shows a server expiry policy refusal and keeps the editor open", async () => {
    state.mutate.mockRejectedValueOnce({
      response: {
        status: 400,
        data: { result: "This key has a fixed expiry." },
      },
    });
    show();
    save();
    await screen.findByRole("alert");
    expect(screen.getByRole("alert")).toHaveTextContent(
      "This key has a fixed expiry.",
    );
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("resets an unsaved expiry change when another key opens", () => {
    const view = show();
    fireEvent.click(screen.getByRole("button", { name: "Clear expiry" }));
    view.rerender(
      <EditKeyDialog
        open
        onClose={vi.fn()}
        keyData={{ id: "key-b", name: "Other key" }}
        gatewayId="default"
      />,
    );
    save();
    expect(state.mutate.mock.calls[0][0]).toMatchObject({ keyId: "key-b" });
    expect(state.mutate.mock.calls[0][0]).not.toHaveProperty("expires_at");
  });

  it("keeps every field at the 28px field height", () => {
    show();
    expect(
      document.querySelector(
        ".MuiDialog-paper .MuiAutocomplete-inputRoot.MuiInputBase-sizeSmall",
      ),
    ).not.toBeNull();
    // A small picker pads to 36px without the dialog rule. jsdom doesn't rank
    // rules by specificity, so check the rule is on the page; heights were
    // measured live.
    const css = [...document.querySelectorAll("style")]
      .map((tag) => tag.textContent)
      .join("");
    expect(css).toMatch(
      /\.MuiAutocomplete-root \.MuiAutocomplete-inputRoot\.MuiInputBase-sizeSmall\{padding-top:2px;padding-bottom:2px;\}/,
    );
    // The expiry is the gateway date field, now 28px like the rest. Check the
    // rule on the expiry field's own class, not any 28px input on the page.
    const expiryRoot = screen
      .getByLabelText("Expiry")
      .closest(".MuiFormControl-root");
    const ownClass = [...expiryRoot.classList].find((c) =>
      c.startsWith("css-"),
    );
    expect(ownClass).toBeDefined();
    expect(css).toMatch(
      new RegExp(`\\.${ownClass} \\.MuiInputBase-root\\{height:28px;`),
    );
  });
});

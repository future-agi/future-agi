import React from "react";
import PropTypes from "prop-types";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import ReauthDialog, { useReauthPrompt } from "../ReauthDialog";

const TOKEN = "omega_delegate_fixture.token";

function Host({ stepUp, readMethods, onReady }) {
  const { request, dialog } = useReauthPrompt({ stepUp, readMethods });
  onReady(request);
  return <div>{dialog}</div>;
}

Host.propTypes = {
  stepUp: PropTypes.object.isRequired,
  readMethods: PropTypes.func.isRequired,
  onReady: PropTypes.func.isRequired,
};

const account = (value) => ({
  password: false,
  passkey: false,
  provider: null,
  ...value,
});
const setup = (
  stepUp,
  readMethods = async () => account({ password: true, passkey: true }),
) => {
  let request;
  render(
    <Host
      stepUp={stepUp}
      readMethods={readMethods}
      onReady={(fn) => {
        request = fn;
      }}
    />,
  );
  return (reason = "commands.run", signal) => {
    let promise;
    act(() => {
      promise = request({
        reason,
        signal: signal ?? new AbortController().signal,
      });
    });
    return promise;
  };
};

const stepUpOf = (overrides = {}) => ({
  passkeySupported: () => true,
  password: vi.fn(async () => ({ state: "done", token: TOKEN })),
  passkey: vi.fn(async () => ({ state: "done", token: TOKEN })),
  ...overrides,
});

describe("the step-up dialog", () => {
  it("shows the fixed title for the reason and nothing for an unknown one", async () => {
    const stepUp = stepUpOf();
    const ask = setup(stepUp);
    ask("commands.run");
    expect(
      await screen.findByText("Run a command in the Console"),
    ).toBeTruthy();
  });

  it("answers done with the token after a password", async () => {
    const stepUp = stepUpOf();
    const ask = setup(stepUp);
    const answer = ask();
    fireEvent.change(await screen.findByLabelText(/password/i), {
      target: { value: "hunter2" },
    });
    fireEvent.click(screen.getByRole("button", { name: /confirm/i }));
    await expect(answer).resolves.toEqual({ state: "done", token: TOKEN });
    expect(stepUp.password).toHaveBeenCalledWith("hunter2", expect.any(Object));
    await waitFor(() =>
      expect(screen.queryByText("Run a command in the Console")).toBeNull(),
    );
  });

  it("answers done after a passkey", async () => {
    const stepUp = stepUpOf();
    const ask = setup(stepUp);
    const answer = ask();
    fireEvent.click(await screen.findByRole("button", { name: /passkey/i }));
    await expect(answer).resolves.toEqual({ state: "done", token: TOKEN });
    expect(stepUp.passkey).toHaveBeenCalledTimes(1);
  });

  it("hides the passkey choice where WebAuthn is unsupported", async () => {
    const ask = setup(stepUpOf({ passkeySupported: () => false }));
    ask();
    await screen.findByLabelText(/password/i);
    expect(screen.queryByRole("button", { name: /passkey/i })).toBeNull();
  });

  it("answers cancelled when the person cancels", async () => {
    const ask = setup(stepUpOf());
    const answer = ask();
    fireEvent.click(await screen.findByRole("button", { name: /cancel/i }));
    await expect(answer).resolves.toEqual({ state: "cancelled" });
  });

  it("answers failed on a failed step-up and shows its own line", async () => {
    const ask = setup(
      stepUpOf({ password: vi.fn(async () => ({ state: "failed" })) }),
    );
    const answer = ask();
    fireEvent.change(await screen.findByLabelText(/password/i), {
      target: { value: "bad" },
    });
    fireEvent.click(screen.getByRole("button", { name: /confirm/i }));
    await expect(answer).resolves.toEqual({ state: "failed" });
    expect(await screen.findByText(/couldn.t confirm/i)).toBeTruthy();
  });

  it("closes with no answer when the request is aborted, and drops a late result", async () => {
    let finish;
    const stepUp = stepUpOf({
      password: vi.fn(
        () =>
          new Promise((resolve) => {
            finish = resolve;
          }),
      ),
    });
    const controller = new AbortController();
    const ask = setup(stepUp);
    const answer = ask("commands.run", controller.signal);
    const settled = vi.fn();
    answer.then(settled);
    fireEvent.change(await screen.findByLabelText(/password/i), {
      target: { value: "pw" },
    });
    fireEvent.click(screen.getByRole("button", { name: /confirm/i }));
    act(() => controller.abort());
    await waitFor(() =>
      expect(screen.queryByText("Run a command in the Console")).toBeNull(),
    );
    await act(async () => finish({ state: "done", token: TOKEN }));
    expect(settled).not.toHaveBeenCalled();
  });
});

describe("an account that signs in with Google, GitHub or Microsoft", () => {
  afterEach(() => vi.restoreAllMocks());
  const comeBack = (event) =>
    act(async () => {
      if (event === "focus") window.dispatchEvent(new Event("focus"));
      else document.dispatchEvent(new Event("visibilitychange"));
    });

  it.each([
    ["google", "You sign in with Google, and your account has neither yet."],
    ["github", "You sign in with GitHub, and your account has neither yet."],
    [
      "microsoft",
      "You sign in with Microsoft, and your account has neither yet.",
    ],
    [null, "Your account has neither yet."],
  ])(
    "asks for no password it does not have, and points to a passkey (%s)",
    async (provider, line) => {
      const open = vi.spyOn(window, "open").mockImplementation(() => null);
      const stepUp = stepUpOf();
      const ask = setup(stepUp, async () => account({ provider }));
      const settled = vi.fn();
      ask().then(settled);

      expect(await screen.findByText(new RegExp(line))).toBeInTheDocument();
      expect(screen.queryByLabelText(/password/i)).toBeNull();
      expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull();
      expect(
        screen.queryByRole("button", { name: "Use a passkey" }),
      ).toBeNull();
      // A new social sign-in is not a step-up: it is not offered as one.
      expect(screen.queryByRole("button", { name: /sign in/i })).toBeNull();

      fireEvent.click(
        screen.getByRole("button", { name: "Open profile settings" }),
      );
      expect(open).toHaveBeenCalledWith(
        "/dashboard/settings/profile-settings",
        "_blank",
        "noopener,noreferrer",
      );
      // The command still waits, and nothing was checked for it.
      expect(settled).not.toHaveBeenCalled();
      expect(stepUp.password).not.toHaveBeenCalled();
      expect(stepUp.passkey).not.toHaveBeenCalled();
    },
  );

  it.each(["visibilitychange", "focus"])(
    "takes the passkey added meanwhile, for the same request (%s)",
    async (event) => {
      let methods = account({ provider: "google" });
      const stepUp = stepUpOf();
      const ask = setup(stepUp, async () => methods);
      const answer = ask();
      await screen.findByRole("button", { name: "Open profile settings" });

      // Back without one: nothing changes.
      await comeBack(event);
      expect(
        screen.getByRole("button", { name: "Open profile settings" }),
      ).toBeInTheDocument();

      methods = account({ provider: "google", passkey: true });
      await comeBack(event);
      fireEvent.click(
        await screen.findByRole("button", { name: "Use a passkey" }),
      );
      expect(screen.queryByText(/has neither yet/)).toBeNull();
      await expect(answer).resolves.toEqual({ state: "done", token: TOKEN });
      expect(stepUp.passkey).toHaveBeenCalledTimes(1);
    },
  );

  it("keeps what it said when the account cannot be read on the way back", async () => {
    const readMethods = vi
      .fn()
      .mockResolvedValueOnce(account({ provider: "google" }))
      .mockRejectedValue(new Error("offline"));
    const ask = setup(stepUpOf(), readMethods);
    ask();
    await screen.findByText(/has neither yet/);
    await comeBack("focus");
    expect(readMethods).toHaveBeenCalledTimes(2);
    expect(screen.getByText(/has neither yet/)).toBeInTheDocument();
    expect(screen.queryByLabelText(/password/i)).toBeNull();
  });

  it("offers a passkey beside a password its owner may not know", async () => {
    const stepUp = stepUpOf();
    const ask = setup(stepUp, async () =>
      account({ provider: "github", password: true }),
    );
    const answer = ask();
    expect(
      await screen.findByText(/Don't know your password\?/),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Open profile settings" }),
    ).toBeEnabled();
    const field = screen.getByLabelText("Password");
    fireEvent.change(field, { target: { value: "hun" } });
    // Coming back reads the account again and keeps what was typed.
    await comeBack("focus");
    expect(screen.getByLabelText("Password")).toHaveValue("hun");
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await expect(answer).resolves.toEqual({ state: "done", token: TOKEN });
  });

  it("says so when this browser cannot use a passkey", async () => {
    const ask = setup(stepUpOf({ passkeySupported: () => false }), async () =>
      account({ provider: "google", passkey: true }),
    );
    const answer = ask();
    expect(
      await screen.findByText(/this browser can't use passkeys/),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Open profile settings" }),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: "Use a passkey" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await expect(answer).resolves.toEqual({ state: "cancelled" });
  });
});

describe("a session the organization's single sign-on started", () => {
  it("offers nothing the server would refuse, says why, and can be cancelled", async () => {
    const stepUp = stepUpOf();
    const readMethods = vi.fn(async () => account({ singleSignOn: true }));
    const ask = setup(stepUp, readMethods);
    const answer = ask();
    expect(
      await screen.findByText(
        "Running a command needs a check with a passkey or your password. Your organization's single sign-on started this session, so it can't make that check. To run a command, sign out and sign in with your own password or passkey.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText(/password/i)).toBeNull();
    for (const name of ["Confirm", "Use a passkey", "Open profile settings"]) {
      expect(screen.queryByRole("button", { name })).toBeNull();
    }
    // Coming back to the tab cannot change it.
    await act(async () => window.dispatchEvent(new Event("focus")));
    expect(readMethods).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await expect(answer).resolves.toEqual({ state: "cancelled" });
    expect(stepUp.password).not.toHaveBeenCalled();
    expect(stepUp.passkey).not.toHaveBeenCalled();
  });
});

describe("while the account is being read", () => {
  it("shows no field yet, and can be cancelled", async () => {
    let release;
    const ask = setup(
      stepUpOf(),
      () =>
        new Promise((resolve) => {
          release = resolve;
        }),
    );
    const answer = ask();
    expect(
      await screen.findByText(/Checking how you can confirm/),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText(/password/i)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await expect(answer).resolves.toEqual({ state: "cancelled" });
    await act(async () => release(account({ password: true })));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it.each([
    ["the read fails", () => Promise.reject(new Error("offline"))],
    ["an older server names no methods", async () => ({ provider: null })],
  ])("offers every method when %s", async (_name, readMethods) => {
    setup(stepUpOf(), readMethods)();
    expect(await screen.findByLabelText("Password")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Use a passkey" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Open profile settings" }),
    ).toBeNull();
  });
});

it("can be cancelled, closed and left with Escape", () => {
  const onCancel = vi.fn();
  render(
    <ReauthDialog
      title="Run a command in the Console"
      phase="choose"
      onPassword={vi.fn()}
      onPasskey={vi.fn()}
      onCancel={onCancel}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  fireEvent.click(screen.getByRole("button", { name: "Close" }));
  fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
  expect(onCancel).toHaveBeenCalledTimes(3);
  expect(screen.queryByRole("button", { name: /sign in/i })).toBeNull();
});

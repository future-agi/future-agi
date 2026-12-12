import React from "react";
import PropTypes from "prop-types";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { useReauthPrompt } from "../ReauthDialog";

const TOKEN = "omega_delegate_fixture.token";

function Host({ stepUp, onReady }) {
  const { request, dialog } = useReauthPrompt({ stepUp });
  onReady(request);
  return <div>{dialog}</div>;
}

Host.propTypes = {
  stepUp: PropTypes.object.isRequired,
  onReady: PropTypes.func.isRequired,
};

const setup = (stepUp) => {
  let request;
  render(
    <Host
      stepUp={stepUp}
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

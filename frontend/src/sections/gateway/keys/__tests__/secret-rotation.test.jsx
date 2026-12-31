// TH-14033: rotate a key's secret in place, with a grace period for the old one.
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";

import { enqueueSnackbar } from "notistack";
import { AUTH_REPLAY_MASK_CLASS } from "src/utils/sessionReplayPolicy";
import RotateSecretDialog from "../RotateSecretDialog";
import SecretRotationSection from "../SecretRotationSection";
import {
  CONFIG_KEY_ROTATE_REASON,
  DEFAULT_GRACE_PERIOD,
  GRACE_PERIOD_OPTIONS,
  OTHER_PERSON_ROTATE_REASON,
  canRotateSecret,
  isConfigKey,
  previousSecretActive,
  rotateSecretRefusal,
} from "../secretRotation";

const state = vi.hoisted(() => ({
  rotate: null,
  rotateReset: null,
  endGrace: null,
  rotatePending: false,
  rotateError: null,
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("../hooks/useApiKeys", () => ({
  useRotateApiKeySecret: () => ({
    mutate: state.rotate,
    reset: state.rotateReset,
    isPending: state.rotatePending,
    isError: Boolean(state.rotateError),
    error: state.rotateError,
  }),
  useEndApiKeyGracePeriod: () => ({
    mutate: state.endGrace,
    isPending: false,
  }),
}));

const KEY = {
  id: "row-1",
  name: "billing-service",
  status: "active",
  keyPrefix: "sk-agentcc-0...",
  organization: "org-a",
};

const IN_A_DAY = new Date(Date.now() + 24 * 3600 * 1000).toISOString();

beforeEach(() => {
  state.rotate = vi.fn();
  state.rotateReset = vi.fn();
  state.endGrace = vi.fn();
  state.rotatePending = false;
  state.rotateError = null;
});

describe("secretRotation helpers", () => {
  it("offers None, 1 hour, 24 hours, 7 days and 30 days, 24 hours by default", () => {
    expect(GRACE_PERIOD_OPTIONS.map((o) => o.value)).toEqual([
      "none",
      "1h",
      "24h",
      "7d",
      "30d",
    ]);
    expect(DEFAULT_GRACE_PERIOD).toBe("24h");
  });

  it("lets whoever may revoke rotate an active key, never a config.yaml key", () => {
    const allow = () => true;
    expect(canRotateSecret(KEY, allow)).toBe(true);
    expect(canRotateSecret(KEY, () => false)).toBe(false);
    expect(canRotateSecret({ ...KEY, status: "revoked" }, allow)).toBe(false);
    const configKey = { ...KEY, source: "config" };
    expect(isConfigKey(configKey)).toBe(true);
    expect(canRotateSecret(configKey, allow)).toBe(false);
    expect(CONFIG_KEY_ROTATE_REASON).toMatch(/config\.yaml/);
    expect(rotateSecretRefusal(configKey, "me")).toBe(CONFIG_KEY_ROTATE_REASON);
  });

  it("keeps another person's key for them, and says so", () => {
    const allow = () => true;
    const theirs = { ...KEY, user: "someone-else" };
    expect(canRotateSecret(theirs, allow, "me")).toBe(false);
    expect(rotateSecretRefusal(theirs, "me")).toBe(OTHER_PERSON_ROTATE_REASON);

    for (const user of ["me", null, undefined]) {
      const key = { ...KEY, user };
      expect(canRotateSecret(key, allow, "me")).toBe(true);
      expect(rotateSecretRefusal(key, "me")).toBeNull();
    }
  });

  it("reads whether the previous secret still works", () => {
    expect(previousSecretActive({ previousKeyExpiresAt: IN_A_DAY })).toBe(true);
    expect(
      previousSecretActive({
        previousKeyExpiresAt: IN_A_DAY,
        previousSecretActive: false,
      }),
    ).toBe(false);
    expect(
      previousSecretActive({
        previousKeyExpiresAt: new Date(Date.now() - 1000).toISOString(),
      }),
    ).toBe(false);
    expect(previousSecretActive({})).toBe(false);
  });
});

describe("RotateSecretDialog", () => {
  it("rotates with the chosen grace period and shows the new secret once", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    state.rotate.mockImplementation((vars, { onSuccess }) =>
      onSuccess({
        secret: "sk-agentcc-new-secret-value",
        gracePeriod: vars.gracePeriod,
        key: {
          ...KEY,
          previousSecretActive: true,
          previousKeyExpiresAt: IN_A_DAY,
        },
        warning: null,
      }),
    );
    render(<RotateSecretDialog open keyData={KEY} onClose={onClose} />);

    expect(
      screen.getByText(
        /keeps its ID, name, budget, models, providers and limits/,
      ),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("24 hours (default)")).toBeChecked();
    expect(screen.queryByTestId("rotated-secret")).not.toBeInTheDocument();

    await user.click(screen.getByLabelText("7 days"));
    await user.click(screen.getByRole("button", { name: "Rotate secret" }));

    expect(state.rotate).toHaveBeenCalledWith(
      { keyId: "row-1", gracePeriod: "7d" },
      expect.any(Object),
    );
    expect(screen.getByTestId("rotated-secret")).toHaveTextContent(
      "sk-agentcc-new-secret-value",
    );
    // Session replay keeps only an empty box for the secret.
    expect(screen.getByTestId("rotated-secret")).toHaveClass("ph-no-capture");
    expect(screen.getByTestId("rotated-secret")).toHaveAttribute(
      "data-sentry-block",
    );
    expect(screen.getByText(/It will not be shown again/)).toBeInTheDocument();
    expect(screen.getByTestId("rotated-previous-until")).toHaveTextContent(
      /previous secret keeps working until/,
    );

    await user.click(screen.getByRole("button", { name: "Copy" }));
    await waitFor(async () =>
      expect(await navigator.clipboard.readText()).toBe(
        "sk-agentcc-new-secret-value",
      ),
    );
    expect(screen.getByRole("button", { name: "Copied" })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(onClose).toHaveBeenCalledWith(
      expect.objectContaining({ id: "row-1" }),
    );
  });

  it("warns that no grace period breaks apps on the old secret at once", async () => {
    const user = userEvent.setup();
    render(<RotateSecretDialog open keyData={KEY} onClose={vi.fn()} />);
    await user.click(screen.getByLabelText("None"));
    expect(
      screen.getByText(/start getting 401 errors within about a minute/),
    ).toBeInTheDocument();
    expect(screen.getByText(/revoke the key instead/)).toBeInTheDocument();
  });

  it("keeps the new secret on screen: backdrop, Escape and no close cross", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    state.rotate.mockImplementation((vars, { onSuccess }) =>
      onSuccess({
        secret: "sk-agentcc-keep-me",
        gracePeriod: "24h",
        key: {
          ...KEY,
          previousSecretActive: true,
          previousKeyExpiresAt: IN_A_DAY,
        },
        warning: null,
      }),
    );
    render(<RotateSecretDialog open keyData={KEY} onClose={onClose} />);
    // Before the rotation the dialog closes like any other.
    expect(screen.getByRole("button", { name: "Close" })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Rotate secret" }));
    expect(screen.getByTestId("rotated-secret")).toHaveTextContent(
      "sk-agentcc-keep-me",
    );
    expect(
      screen.queryByRole("button", { name: "Close" }),
    ).not.toBeInTheDocument();

    await user.keyboard("{Escape}");
    const backdrop = document.querySelector(".MuiBackdrop-root");
    expect(backdrop).toBeTruthy();
    await user.click(backdrop);

    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByTestId("rotated-secret")).toHaveTextContent(
      "sk-agentcc-keep-me",
    );

    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("closes on Escape before anything is rotated", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    render(<RotateSecretDialog open keyData={KEY} onClose={onClose} />);
    await user.keyboard("{Escape}");
    expect(onClose).toHaveBeenCalledWith(null);
    expect(state.rotate).not.toHaveBeenCalled();
  });

  it("warns that rotating again ends a grace period that is running", () => {
    render(
      <RotateSecretDialog
        open
        keyData={{
          ...KEY,
          previousKeyPrefix: "sk-agentcc-a1b2c3...",
          previousKeyExpiresAt: IN_A_DAY,
          previousSecretActive: true,
        }}
        onClose={vi.fn()}
      />,
    );
    const warning = screen.getByTestId("rotate-ends-running-grace");
    expect(warning).toHaveTextContent(/A grace period is already running/);
    expect(warning).toHaveTextContent("sk-agentcc-a1b2c3...");
    expect(warning).toHaveTextContent(/Rotating again ends it immediately/);
  });

  it("does not warn about a grace period when none is running", () => {
    const { rerender } = render(
      <RotateSecretDialog open keyData={KEY} onClose={vi.fn()} />,
    );
    expect(
      screen.queryByTestId("rotate-ends-running-grace"),
    ).not.toBeInTheDocument();
    rerender(
      <RotateSecretDialog
        open
        keyData={{
          ...KEY,
          previousKeyPrefix: "sk-agentcc-a1b2c3...",
          previousKeyExpiresAt: new Date(Date.now() - 1000).toISOString(),
          previousSecretActive: false,
        }}
        onClose={vi.fn()}
      />,
    );
    expect(
      screen.queryByTestId("rotate-ends-running-grace"),
    ).not.toBeInTheDocument();
  });

  it("shows the gateway warning when the gateway was not reached", async () => {
    const user = userEvent.setup();
    state.rotate.mockImplementation((vars, { onSuccess }) =>
      onSuccess({
        secret: "sk-agentcc-x",
        gracePeriod: "24h",
        key: {
          ...KEY,
          previousSecretActive: true,
          previousKeyExpiresAt: IN_A_DAY,
        },
        warning: "Secret rotated, but the gateway could not be reached.",
      }),
    );
    render(<RotateSecretDialog open keyData={KEY} onClose={vi.fn()} />);
    await user.click(screen.getByRole("button", { name: "Rotate secret" }));
    expect(
      screen.getByText("Secret rotated, but the gateway could not be reached."),
    ).toBeInTheDocument();
  });

  it("reports a refused rotation without showing a secret", () => {
    state.rotateError = {
      result: "Only an active key can have its secret rotated",
    };
    render(<RotateSecretDialog open keyData={KEY} onClose={vi.fn()} />);
    expect(
      screen.getByText(/The secret was not rotated: Only an active key/),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("rotated-secret")).not.toBeInTheDocument();
  });
});

describe("SecretRotationSection", () => {
  const rotated = {
    ...KEY,
    secretRotatedAt: new Date(Date.now() - 3600 * 1000).toISOString(),
    previousKeyPrefix: "sk-agentcc-a...",
    previousKeyExpiresAt: IN_A_DAY,
    previousSecretActive: true,
    previousSecretLastUsedAt: new Date(Date.now() - 60 * 1000).toISOString(),
    previousSecretRequestCount: 42,
  };

  it("shows until when the previous secret works and when it was last used", () => {
    render(<SecretRotationSection keyData={rotated} live canEndGrace />);
    expect(screen.getByText("Previous secret valid until")).toBeInTheDocument();
    expect(screen.getByText("Previous secret last used")).toBeInTheDocument();
    expect(screen.getByText("42 since the rotation")).toBeInTheDocument();
    expect(screen.getByText("sk-agentcc-a...")).toBeInTheDocument();
  });

  it("shows the previous secret's use as unknown when there is no count", () => {
    render(
      <SecretRotationSection
        keyData={{
          ...rotated,
          previousSecretLastUsedAt: null,
          previousSecretRequestCount: null,
        }}
        live
        canEndGrace
      />,
    );
    // The last use and the request count both read as unknown.
    expect(screen.getAllByText("Unknown")).toHaveLength(2);
    expect(screen.queryByText(/since the rotation/)).not.toBeInTheDocument();
  });

  it("shows a counted 0 as no use since the rotation", () => {
    render(
      <SecretRotationSection
        keyData={{
          ...rotated,
          previousSecretLastUsedAt: null,
          previousSecretRequestCount: 0,
        }}
        live
        canEndGrace
      />,
    );
    expect(screen.getByText("Not since the rotation")).toBeInTheDocument();
    expect(screen.getByText("0 since the rotation")).toBeInTheDocument();
    expect(screen.queryByText("Unknown")).not.toBeInTheDocument();
  });

  it("ends the grace period after a confirm step", async () => {
    const user = userEvent.setup();
    const onChanged = vi.fn();
    state.endGrace.mockImplementation((id, { onSuccess }) =>
      onSuccess({ key: { ...rotated, previousSecretActive: false } }),
    );
    render(
      <SecretRotationSection
        keyData={rotated}
        live
        canEndGrace
        onChanged={onChanged}
      />,
    );
    await user.click(
      screen.getByRole("button", { name: "End grace period now" }),
    );
    expect(state.endGrace).not.toHaveBeenCalled();
    expect(screen.getByText("End the grace period now?")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "End grace period" }));
    expect(state.endGrace).toHaveBeenCalledWith("row-1", expect.any(Object));
    expect(onChanged).toHaveBeenCalled();
  });

  it("offers no End grace period once the previous secret stopped", () => {
    render(
      <SecretRotationSection
        keyData={{ ...rotated, previousSecretActive: false }}
        live
        canEndGrace
      />,
    );
    expect(screen.getByText("Previous secret stopped")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "End grace period now" }),
    ).not.toBeInTheDocument();
  });

  it("offers no End grace period to someone who may not revoke the key", () => {
    render(
      <SecretRotationSection keyData={rotated} live canEndGrace={false} />,
    );
    expect(
      screen.queryByRole("button", { name: "End grace period now" }),
    ).not.toBeInTheDocument();
  });
});

describe("RotateSecretDialog's new secret", () => {
  const showSecret = async () => {
    state.rotate.mockImplementation((_vars, { onSuccess }) =>
      onSuccess({ secret: "sk-agentcc-shown-once", key: KEY, warning: null }),
    );
    const user = userEvent.setup();
    render(<RotateSecretDialog open keyData={KEY} onClose={vi.fn()} />);
    await user.click(screen.getByRole("button", { name: "Rotate secret" }));
    return user;
  };

  it("is kept out of session replays", async () => {
    await showSecret();
    expect(screen.getByTestId("rotated-secret")).toHaveClass(
      AUTH_REPLAY_MASK_CLASS,
    );
  });

  it("does not read Copied when the clipboard refused it", async () => {
    const user = await showSecret();
    vi.spyOn(navigator.clipboard, "writeText").mockRejectedValue(
      new Error("denied"),
    );
    await user.click(screen.getByRole("button", { name: "Copy" }));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Could not copy to clipboard",
        { variant: "error" },
      ),
    );
    expect(screen.queryByRole("button", { name: "Copied" })).toBeNull();
    expect(screen.getByRole("button", { name: "Copy" })).toBeInTheDocument();
  });
});

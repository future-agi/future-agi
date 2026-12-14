import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import OneTimeSecretField from "../OneTimeSecretField";
import {
  AUTH_REPLAY_MASK_CLASS,
  REPLAY_BLOCK_CLASS,
  maskReplayInput,
} from "src/utils/sessionReplayPolicy";

describe("OneTimeSecretField", () => {
  it("applies replay mask and block classes to the field and native input and masks its value", () => {
    render(
      <OneTimeSecretField
        size="small"
        label="One-time credential"
        value="cred-example-value"
      />,
    );

    const input = screen.getByLabelText("One-time credential");
    expect(input).toHaveAttribute("readonly");
    expect(input).toHaveClass(AUTH_REPLAY_MASK_CLASS);
    expect(input).toHaveClass(REPLAY_BLOCK_CLASS);
    expect(input).toHaveAttribute("data-sentry-block");
    expect(input.closest(`.${AUTH_REPLAY_MASK_CLASS}`)).not.toBeNull();
    expect(input.closest(`.${REPLAY_BLOCK_CLASS}`)).not.toBeNull();
    expect(maskReplayInput(input.value, input)).toBe(
      "*".repeat("cred-example-value".length),
    );
  });
});

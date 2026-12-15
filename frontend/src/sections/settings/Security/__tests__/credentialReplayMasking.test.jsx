import PropTypes from "prop-types";
import { describe, it, expect, vi } from "vitest";
import { useForm } from "react-hook-form";
import { render, screen } from "src/utils/test-utils";
import RecoveryCodesDialog from "../RecoveryCodesDialog";
import APIKeyForm from "src/components/custom-model-dropdown/APIKeyForm";
import { REPLAY_BLOCK_CLASS } from "src/utils/sessionReplayPolicy";

vi.mock("src/components/iconify", () => ({
  default: () => <span data-testid="iconify" />,
}));

vi.mock("src/components/form-code-editor", () => ({
  FormCodeEditor: () => <div data-testid="code-editor" />,
}));

function ApiKeyFormHarness({ isJsonKey = false }) {
  const { control } = useForm({ defaultValues: { key: "" } });
  return <APIKeyForm control={control} isJsonKey={isJsonKey} />;
}

ApiKeyFormHarness.propTypes = {
  isJsonKey: PropTypes.bool,
};

describe("Replay masking on credential dialogs and forms", () => {
  it("marks the recovery codes grid as replay-blocked", () => {
    render(
      <RecoveryCodesDialog
        open
        codes={["ABCD-1234", "EFGH-5678"]}
        onClose={vi.fn()}
      />,
    );

    const codeEl = screen.getByText("ABCD-1234");
    const blockedAncestor = codeEl.closest(
      `[data-sentry-block].${REPLAY_BLOCK_CLASS}`,
    );
    expect(blockedAncestor).not.toBeNull();
  });

  it("marks APIKeyForm plain-text and JSON inputs as replay-blocked", () => {
    const { container, rerender } = render(<ApiKeyFormHarness />);
    const input = container.querySelector("input");
    expect(
      input?.closest(`[data-sentry-block].${REPLAY_BLOCK_CLASS}`),
    ).not.toBeNull();

    rerender(<ApiKeyFormHarness isJsonKey />);
    const editor = screen.getByTestId("code-editor");
    expect(
      editor.closest(`[data-sentry-block].${REPLAY_BLOCK_CLASS}`),
    ).not.toBeNull();
  });
});

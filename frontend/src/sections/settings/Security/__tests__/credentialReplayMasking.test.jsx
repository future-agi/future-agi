import PropTypes from "prop-types";
import { describe, it, expect, vi } from "vitest";
import { useForm } from "react-hook-form";
import { render, screen, fireEvent } from "src/utils/test-utils";
import RecoveryCodesDialog from "../RecoveryCodesDialog";
import TotpSetupDialog from "../TotpSetupDialog";
import CreateSecretModal from "src/sections/common/SecretSelect/CreateSecretModal";
import OneTimeKeyReveal from "src/sections/gateway/keys/OneTimeKeyReveal";
import APIKeyForm from "src/components/custom-model-dropdown/APIKeyForm";
import {
  AUTH_REPLAY_MASK_CLASS,
  REPLAY_BLOCK_CLASS,
} from "src/utils/sessionReplayPolicy";

vi.mock("src/components/iconify", () => ({
  default: () => <span data-testid="iconify" />,
}));

vi.mock("src/components/form-code-editor", () => ({
  FormCodeEditor: () => <div data-testid="code-editor" />,
}));

vi.mock("src/routes/hooks", () => ({
  useRouter: () => ({ push: vi.fn() }),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      post: vi.fn().mockResolvedValue({
        data: {
          secret: "JBSWY3DPEHPK3PXP",
          qr_code: "data:image/png;base64,iVBORw0KGgo=",
        },
      }),
    },
  };
});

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

  it("marks TOTP QR code and manual secret as replay-blocked", async () => {
    render(<TotpSetupDialog open onClose={vi.fn()} onSuccess={vi.fn()} />);

    const secretEl = await screen.findByText("JBSWY3DPEHPK3PXP");
    expect(
      secretEl.closest(
        `[data-sentry-block].${REPLAY_BLOCK_CLASS}.${AUTH_REPLAY_MASK_CLASS}`,
      ),
    ).not.toBeNull();

    const qrImg = screen.getByAltText("TOTP QR Code");
    expect(
      qrImg.closest(`[data-sentry-block].${REPLAY_BLOCK_CLASS}`),
    ).not.toBeNull();
  });

  it("marks one-time gateway key display as replay-blocked when revealed", () => {
    render(
      <OneTimeKeyReveal
        reveal={{
          name: "checkout-service",
          secret: "fi_gw_test_one_time_secret_12345",
        }}
        gatewayId="gw-1"
        baseUrl="https://gw.example.com"
        onClose={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Show key" }));
    const secretEl = screen.getByText("fi_gw_test_one_time_secret_12345");
    expect(
      secretEl.closest(
        `[data-sentry-block].${REPLAY_BLOCK_CLASS}.${AUTH_REPLAY_MASK_CLASS}`,
      ),
    ).not.toBeNull();
  });

  it("marks CreateSecretModal secret input as password and replay-blocked", () => {
    render(<CreateSecretModal open onClose={vi.fn()} />);

    const secretInput = screen.getByPlaceholderText("Enter key");
    expect(secretInput).toHaveAttribute("type", "password");
    expect(
      secretInput.closest(
        `[data-sentry-block].${REPLAY_BLOCK_CLASS}.${AUTH_REPLAY_MASK_CLASS}`,
      ),
    ).not.toBeNull();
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

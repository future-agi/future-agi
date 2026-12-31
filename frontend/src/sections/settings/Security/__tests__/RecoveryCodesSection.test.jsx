import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import RecoveryCodesSection from "../RecoveryCodesSection";

const mocks = vi.hoisted(() => ({ post: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post },
  endpoints: {
    twoFactor: {
      recoveryCodes: {
        regenerate: "/accounts/2fa/recovery-codes/regenerate/",
      },
    },
  },
}));

const regenerateWith = async (props, label, value) => {
  render(
    <RecoveryCodesSection remaining={3} onStatusChange={vi.fn()} {...props} />,
  );
  fireEvent.click(screen.getByRole("button", { name: "Regenerate" }));
  fireEvent.change(await screen.findByLabelText(label), { target: { value } });
  fireEvent.click(screen.getAllByRole("button", { name: "Regenerate" }).at(-1));
};

describe("RecoveryCodesSection", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.post.mockResolvedValue({ data: { recovery_codes: ["abcd-efgh"] } });
  });

  it.each([
    [
      "the authenticator code",
      { hasTotp: true },
      "Authentication code",
      "123456",
      { code: "123456" },
    ],
    [
      "the password of a passkey-only account",
      { hasTotp: false, hasPassword: true },
      "Password",
      "Secret1!",
      { password: "Secret1!" },
    ],
    [
      "a remaining code of a passkey-only account without a password",
      { hasTotp: false, hasPassword: false },
      "Recovery code",
      "wxyz-2345",
      { code: "wxyz-2345" },
    ],
  ])("asks for %s", async (_name, props, label, value, body) => {
    await regenerateWith(props, label, value);
    await waitFor(() =>
      expect(mocks.post).toHaveBeenCalledWith(
        "/accounts/2fa/recovery-codes/regenerate/",
        body,
      ),
    );
    expect(await screen.findByText("abcd-efgh")).toBeInTheDocument();
  });
});

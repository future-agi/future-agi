import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import PropTypes from "prop-types";
import { endOfDay } from "date-fns";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { handleError } from "src/utils/queryErrorHandler";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { REPLAY_BLOCK_CLASS } from "src/utils/sessionReplayPolicy";
import CreateApiKey from "../CreateApiKey";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  trackEvent: vi.fn(),
  trackPostHogEvent: vi.fn(),
  navigate: vi.fn(),
}));

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mocks.navigate,
}));

vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: mocks.trackEvent,
}));

vi.mock("src/utils/PostHog/posthog", () => ({
  trackPostHogEvent: mocks.trackPostHogEvent,
}));

vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post },
  endpoints: {
    keys: { generateSecretKey: "/accounts/key/generate_secret_key/" },
  },
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("src/components/svg-color", () => ({
  default: () => <span data-testid="svg-color" />,
}));

// Stand-in for the MUI picker: the dialog's job is turning the picked date
// into the request, not the calendar UI itself.
vi.mock("@mui/x-date-pickers/DatePicker", () => {
  const DatePicker = ({ label, onChange }) => (
    <input
      aria-label={label}
      onChange={(e) =>
        onChange(e.target.value ? new Date(`${e.target.value}T12:00:00`) : null)
      }
    />
  );
  DatePicker.propTypes = { label: PropTypes.string, onChange: PropTypes.func };
  return { DatePicker };
});

const renderDialog = (props = {}) => {
  const queryClient = new QueryClient({
    mutationCache: new MutationCache({ onError: handleError }),
    defaultOptions: { mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <CreateApiKey open onClose={vi.fn()} refreshGrid={vi.fn()} {...props} />
    </QueryClientProvider>,
  );
};

describe("CreateApiKey", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.post.mockResolvedValue({
      data: {
        status: true,
        result: {
          key_id: "k1",
          key_name: "ci key",
          api_key: "api",
          masked_api_key: "a**i",
          secret_key: "secret",
          masked_secret_key: "s**t",
          expires_at: null,
        },
      },
    });
  });

  it("creates a key without expires_at when no date is picked", async () => {
    renderDialog();

    fireEvent.change(screen.getByLabelText(/Key name/), {
      target: { value: "ci key" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Next" }));

    await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
    expect(mocks.post).toHaveBeenCalledWith(
      "/accounts/key/generate_secret_key/",
      { key_name: "ci key" },
    );
  });

  it("creates a key with the narrower access that was chosen", async () => {
    renderDialog();
    fireEvent.change(screen.getByLabelText(/Key name/), {
      target: { value: "reader" },
    });
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /Access/ }));
    expect(
      screen.getAllByRole("option").map((option) => option.textContent),
    ).toEqual(["Full access", "Read-only (Observe)", "Run evaluations"]);
    fireEvent.click(
      screen.getByRole("option", { name: "Read-only (Observe)" }),
    );
    expect(screen.getByText(/Can't send data/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Next" }));

    await waitFor(() =>
      expect(mocks.post).toHaveBeenCalledWith(
        "/accounts/key/generate_secret_key/",
        { key_name: "reader", scope: "observe:read" },
      ),
    );
  });

  it("offers no narrower access for a key made for a code snippet", () => {
    renderDialog({ showAccess: false });
    expect(
      screen.queryByRole("combobox", { name: /Access/ }),
    ).not.toBeInTheDocument();
  });

  it("explains when to copy both keys after creation", async () => {
    renderDialog();
    const notice = /copy the API key and secret key before closing/i;
    expect(screen.queryByText(notice)).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/Key name/), {
      target: { value: "ci key" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Next" }));

    expect(await screen.findByText(notice)).toHaveTextContent(
      /only copy them here/i,
    );
    expect(screen.getByRole("button", { name: "Done" })).toBeEnabled();
  });

  it("marks only a rejected duplicate name and clears it on edit", async () => {
    const expiryError = "Expiry must be in the future.";
    mocks.post
      .mockRejectedValueOnce({
        statusCode: 400,
        code: "invalid",
        result: "Keys with this already name exists.",
      })
      .mockRejectedValueOnce({
        statusCode: 400,
        code: "invalid",
        result: expiryError,
      });
    renderDialog();
    const name = screen.getByRole("textbox", { name: /Key name/ });
    const next = screen.getByRole("button", { name: "Next" });
    fireEvent.change(name, { target: { value: "ci key" } });
    fireEvent.click(next);

    expect(await screen.findByRole("alert")).toHaveTextContent(/another name/i);
    expect(name).toBeInvalid();
    expect(name).toHaveAccessibleDescription(/name already exists/i);
    expect(enqueueSnackbar).not.toHaveBeenCalled();

    fireEvent.change(name, { target: { value: "new name" } });
    expect(name).toBeValid();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    fireEvent.click(next);
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(expiryError, {
        variant: "error",
      }),
    );
    expect(name).toBeValid();
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
  });

  it("sends the end of the picked day as expires_at", async () => {
    renderDialog();

    fireEvent.change(screen.getByLabelText(/Key name/), {
      target: { value: "ci key" },
    });
    fireEvent.change(screen.getByLabelText("Expires on (optional)"), {
      target: { value: "2099-01-15" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Next" }));

    await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
    expect(mocks.post).toHaveBeenCalledWith(
      "/accounts/key/generate_secret_key/",
      {
        key_name: "ci key",
        expires_at: endOfDay(new Date(2099, 0, 15)).toISOString(),
      },
    );
  });

  it("blocks creation for a past expiry instead of dropping it", () => {
    renderDialog();

    fireEvent.change(screen.getByLabelText(/Key name/), {
      target: { value: "ci key" },
    });
    fireEvent.change(screen.getByLabelText("Expires on (optional)"), {
      target: { value: "2000-01-15" },
    });

    expect(screen.getByRole("button", { name: "Next" })).toBeDisabled();
    fireEvent.keyDown(screen.getByLabelText(/Key name/), { key: "Enter" });
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it("marks the revealed API key and secret key container as replay-blocked", async () => {
    renderDialog();

    fireEvent.change(screen.getByLabelText(/Key name/), {
      target: { value: "ci key" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Next" }));

    const apiKeyInput = await screen.findByLabelText("API key");
    const blockedAncestor = apiKeyInput.closest(
      `[data-sentry-block].${REPLAY_BLOCK_CLASS}`,
    );
    expect(blockedAncestor).not.toBeNull();
  });

  it("keeps Done as the sole primary action by default so shared callers do not navigate away", async () => {
    const onClose = vi.fn();
    renderDialog({ onClose });

    fireEvent.change(screen.getByLabelText(/Key name/), {
      target: { value: "ci key" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Next" }));

    const doneBtn = await screen.findByRole("button", { name: "Done" });
    expect(doneBtn).toBeEnabled();
    expect(
      screen.queryByRole("button", { name: "Set up tracing" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("Next: send your first trace"),
    ).not.toBeInTheDocument();

    fireEvent.click(doneBtn);
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(mocks.navigate).not.toHaveBeenCalled();
    expect(mocks.trackPostHogEvent).toHaveBeenCalledWith("api_key_created", {
      source: "keys_page",
    });
  });

  it("shows next tracing step with replay-blocked env snippet when showTracingHandoff is enabled", async () => {
    renderDialog({ showTracingHandoff: true, source: "keys_page" });

    fireEvent.change(screen.getByLabelText(/Key name/), {
      target: { value: "ci key" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Next" }));

    expect(
      await screen.findByText("Next: send your first trace"),
    ).toBeInTheDocument();
    const snippet = screen.getByTestId("api-key-env-snippet");
    expect(snippet).toHaveTextContent('FI_API_KEY="api"');
    expect(snippet).toHaveTextContent('FI_SECRET_KEY="secret"');
    expect(
      snippet.closest(`[data-sentry-block].${REPLAY_BLOCK_CLASS}`),
    ).not.toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Set up tracing" }));
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/get-started?tab=SetupObsabilityInApplication",
    );

    const serializedEvents = JSON.stringify(mocks.trackEvent.mock.calls);
    expect(serializedEvents).toContain("onboarding_api_key_created");
    expect(serializedEvents).toContain("onboarding_next_step_clicked");
    expect(serializedEvents).not.toContain('"api"');
    expect(serializedEvents).not.toContain('"secret"');
  });

  describe("clipboard copy and manual fallback", () => {
    let originalClipboard;
    let execDescriptor;

    const createKeyAndOpenSecretStep = async (props = {}) => {
      renderDialog(props);
      fireEvent.change(screen.getByLabelText(/Key name/), {
        target: { value: "ci key" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Next" }));
      await screen.findByLabelText("API key");
    };

    beforeEach(() => {
      originalClipboard = navigator.clipboard;
      execDescriptor = Object.getOwnPropertyDescriptor(document, "execCommand");
    });

    afterEach(() => {
      Object.assign(navigator, { clipboard: originalClipboard });
      if (execDescriptor) {
        Object.defineProperty(document, "execCommand", execDescriptor);
      } else {
        delete document.execCommand;
      }
    });

    it("copies secret key via navigator.clipboard when available", async () => {
      const writeText = vi.fn().mockResolvedValue(undefined);
      Object.assign(navigator, { clipboard: { writeText } });

      await createKeyAndOpenSecretStep();
      fireEvent.click(screen.getByRole("button", { name: "Copy secret key" }));

      await waitFor(() => expect(writeText).toHaveBeenCalledWith("secret"));
      expect(enqueueSnackbar).toHaveBeenCalledWith("Copied to clipboard", {
        variant: "success",
      });
      expect(screen.getByLabelText("Secret key")).toHaveValue("s**t");
    });

    it("copies via execCommand inside the dialog on plain HTTP", async () => {
      Object.assign(navigator, { clipboard: undefined });
      let textareaHost = null;
      let copiedValue = "";
      Object.defineProperty(document, "execCommand", {
        configurable: true,
        value: vi.fn(() => {
          const active = document.activeElement;
          textareaHost = active?.parentElement ?? null;
          if (active instanceof HTMLTextAreaElement) {
            copiedValue = active.value.slice(
              active.selectionStart,
              active.selectionEnd,
            );
          }
          return true;
        }),
      });

      await createKeyAndOpenSecretStep();
      const copyBtn = screen.getByRole("button", { name: "Copy secret key" });
      copyBtn.focus();
      fireEvent.click(copyBtn);

      await waitFor(() =>
        expect(enqueueSnackbar).toHaveBeenCalledWith("Copied to clipboard", {
          variant: "success",
        }),
      );
      expect(copiedValue).toBe("secret");
      expect(textareaHost?.closest('[role="dialog"]')).not.toBeNull();
    });

    it("reveals selectable key and reports error when copy fails", async () => {
      Object.assign(navigator, { clipboard: undefined });
      Object.defineProperty(document, "execCommand", {
        configurable: true,
        value: vi.fn(() => false),
      });

      await createKeyAndOpenSecretStep();
      fireEvent.click(screen.getByRole("button", { name: "Copy secret key" }));

      await waitFor(() =>
        expect(screen.getByRole("alert")).toHaveTextContent(
          /could not copy automatically/i,
        ),
      );
      expect(enqueueSnackbar).not.toHaveBeenCalledWith(
        "Copied to clipboard",
        expect.anything(),
      );
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        expect.stringMatching(/could not copy automatically/i),
        { variant: "error" },
      );

      const secretInput = screen.getByLabelText("Secret key");
      expect(secretInput).toHaveValue("secret");
      expect(secretInput).not.toBeDisabled();
      expect(secretInput).toHaveAttribute("readonly");
    });

    it("lets users manually reveal and hide keys without copying", async () => {
      await createKeyAndOpenSecretStep();

      expect(screen.getByLabelText("API key")).toHaveValue("a**i");
      expect(screen.getByLabelText("API key")).toBeDisabled();

      fireEvent.click(screen.getByRole("button", { name: "Show API key" }));
      const apiInput = screen.getByLabelText("API key");
      expect(apiInput).toHaveValue("api");
      expect(apiInput).not.toBeDisabled();
      expect(apiInput).toHaveAttribute("readonly");

      fireEvent.click(screen.getByRole("button", { name: "Hide API key" }));
      expect(screen.getByLabelText("API key")).toHaveValue("a**i");
      expect(screen.getByLabelText("API key")).toBeDisabled();
    });

    it("does not report snippet copied when clipboard copy fails", async () => {
      Object.assign(navigator, { clipboard: undefined });
      Object.defineProperty(document, "execCommand", {
        configurable: true,
        value: vi.fn(() => false),
      });

      await createKeyAndOpenSecretStep({ showTracingHandoff: true });
      fireEvent.click(screen.getByRole("button", { name: "Copy" }));

      await waitFor(() =>
        expect(enqueueSnackbar).toHaveBeenCalledWith(
          expect.stringMatching(/could not copy automatically/i),
          { variant: "error" },
        ),
      );
      expect(enqueueSnackbar).not.toHaveBeenCalledWith(
        "Snippet copied to clipboard",
        expect.anything(),
      );
    });
  });
});

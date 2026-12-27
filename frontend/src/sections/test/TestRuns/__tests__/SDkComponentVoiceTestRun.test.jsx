/* eslint-disable react/prop-types */
import { describe, it, expect, beforeEach, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import SDkComponentVoiceTestRun from "../SDkComponentVoiceTestRun";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get },
  endpoints: {
    runTests: {
      getVoiceSDKCode: (id) => `/simulate/run-tests/${id}/sdk-code/`,
    },
  },
}));

vi.mock("react-syntax-highlighter", () => ({
  Prism: ({ children }) => <pre>{children}</pre>,
}));

vi.mock("src/components/iconify", () => ({ default: () => <span /> }));

// Stands in for the dialog: the key pair it hands over once it is created.
vi.mock("src/sections/keys/view/CreateApiKey", () => ({
  default: ({ open, onCreated }) =>
    open ? (
      <button
        type="button"
        onClick={() =>
          onCreated({ apiKey: "pk-live-123", secretKey: "sk-live-456" })
        }
      >
        Finish key
      </button>
    ) : null,
}));

// Mirrors the live /simulate/run-tests/{id}/sdk-code/ response (snake_case).
const voiceFixture = {
  installation_guide: "VOICE_INSTALL_MARKER",
  sdk_code: "VOICE_SDK_MARKER",
  run_test_id: "rt-1",
  run_test_name: "Run Test",
};

const renderVoice = (agentType) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <SDkComponentVoiceTestRun agentType={agentType} />
    </QueryClientProvider>,
  );
};

describe("SDkComponentVoiceTestRun SDK code (TH-5814)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.get.mockResolvedValue({ data: { result: voiceFixture } });
  });

  it("renders both step code blocks from the snake_case response", async () => {
    const { container } = renderVoice();

    // installation_guide (regressed from installationGuide)
    await waitFor(() =>
      expect(container.textContent).toContain("VOICE_INSTALL_MARKER"),
    );
    // sdk_code (regressed from sdkCode)
    expect(container.textContent).toContain("VOICE_SDK_MARKER");
    expect(container.textContent).toContain("rt-1");
    expect(container.textContent).not.toContain("Code not available");
  });

  it("shows voice users the run ID without the chat callback snippet", async () => {
    const { container } = renderVoice("voice");

    await waitFor(() => expect(container.textContent).toContain("rt-1"));
    expect(container.textContent).not.toContain("VOICE_SDK_MARKER");
  });

  it("fills the snippet with the key created next to it until it is forgotten", async () => {
    const template =
      '# export FI_API_KEY="<YOUR_FI_API_KEY>"\n' +
      '# export FI_SECRET_KEY="<YOUR_FI_SECRET_KEY>"';
    mocks.get.mockResolvedValue({
      data: { result: { ...voiceFixture, sdk_code: template } },
    });
    const { container } = renderVoice("chat");
    await waitFor(() =>
      expect(container.textContent).toContain("<YOUR_FI_API_KEY>"),
    );

    fireEvent.click(screen.getByRole("button", { name: "Create API key" }));
    fireEvent.click(screen.getByRole("button", { name: "Finish key" }));
    expect(container.textContent).toContain('FI_API_KEY="pk-live-123"');
    expect(container.textContent).toContain('FI_SECRET_KEY="sk-live-456"');

    fireEvent.click(screen.getByRole("button", { name: "Forget key" }));
    expect(container.textContent).toContain('FI_API_KEY="<YOUR_FI_API_KEY>"');
    expect(container.textContent).not.toContain("live-");
  });
});

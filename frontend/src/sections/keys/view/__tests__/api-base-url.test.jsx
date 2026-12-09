import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import CreateApiKey from "../CreateApiKey";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  config: {
    HOST_API: "https://api.example.test",
    RUNTIME_CONFIG_MISSING: false,
  },
  copyText: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post },
  endpoints: {
    keys: { generateSecretKey: "/accounts/key/generate_secret_key/" },
  },
}));
vi.mock("src/config-global", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    get HOST_API() {
      return mocks.config.HOST_API;
    },
    get RUNTIME_CONFIG_MISSING() {
      return mocks.config.RUNTIME_CONFIG_MISSING;
    },
  };
});
vi.mock("src/sections/omega/code/clipboard", () => ({
  copyText: mocks.copyText,
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/svg-color", () => ({
  default: () => <span data-testid="svg-color" />,
}));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ user: { id: "synthetic-person" } }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "synthetic-org" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "synthetic-workspace",
    currentWorkspaceName: "Synthetic workspace",
  }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const revealKey = async () => {
  const queryClient = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <CreateApiKey open onClose={vi.fn()} refreshGrid={vi.fn()} />
    </QueryClientProvider>,
  );
  fireEvent.change(screen.getByLabelText(/Key name/), {
    target: { value: "ci key" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Create API key" }));
  await screen.findByLabelText("Secret key");
};

describe("API base URL on the revealed key", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.config.HOST_API = "https://api.example.test";
    mocks.config.RUNTIME_CONFIG_MISSING = false;
    mocks.copyText.mockResolvedValue(true);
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

  it("shows this deployment's API origin, not the app's origin", async () => {
    mocks.config.HOST_API = "https://api.example.test/v1/";
    await revealKey();
    expect(screen.getByLabelText("API base URL")).toHaveValue(
      "https://api.example.test",
    );
    expect(window.location.origin).not.toBe("https://api.example.test");
    expect(
      screen.getByText(
        "Paste this into the API reference's base URL field to try requests against this deployment.",
      ),
    ).toBeInTheDocument();
  });

  it("copies exactly that origin", async () => {
    await revealKey();
    fireEvent.click(screen.getByRole("button", { name: "Copy API base URL" }));
    await waitFor(() => expect(mocks.copyText).toHaveBeenCalled());
    expect(mocks.copyText.mock.calls[0][0]).toBe("https://api.example.test");
  });

  it("hides the row when the API address is unknown", async () => {
    mocks.config.RUNTIME_CONFIG_MISSING = true;
    await revealKey();
    expect(screen.queryByLabelText("API base URL")).toBeNull();
    expect(screen.queryByText(/base URL field/)).toBeNull();
  });

  it("hides the row when the configured address is not a URL", async () => {
    mocks.config.HOST_API = "";
    await revealKey();
    expect(screen.queryByLabelText("API base URL")).toBeNull();
  });

  it("keeps docs links plain: no deployment data", async () => {
    await revealKey();
    for (const link of document.querySelectorAll("a[href]")) {
      const href = link.getAttribute("href");
      expect(href).not.toContain("api_base");
      expect(href).not.toContain("api.example.test");
      expect(href).not.toContain("#");
      expect(href).not.toContain("?");
    }
  });
});

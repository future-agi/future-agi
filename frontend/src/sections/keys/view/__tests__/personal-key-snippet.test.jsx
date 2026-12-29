import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { handleError } from "src/utils/queryErrorHandler";
import { render, screen, fireEvent, waitFor } from "src/utils/test-utils";
import PersonalKeySnippet, { PersonalKeyControl } from "../PersonalKeySnippet";
import { usePersonalKeyText } from "src/components/personal-key-snippet-context";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  authState: { user: { id: "user-1" } },
  orgState: { currentOrganizationId: "org-1" },
  workspaceState: { currentWorkspaceId: "ws-1" },
}));

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => mocks.authState,
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => mocks.orgState,
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => mocks.workspaceState,
}));

// Mock only the HTTP layer and non-essential UI chrome; CreateApiKey and
// @tanstack/react-query run unmocked.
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

vi.mock("@mui/x-date-pickers/DatePicker", () => ({
  // eslint-disable-next-line react/prop-types
  DatePicker: ({ label, onChange }) => (
    <input
      aria-label={label}
      onChange={(e) =>
        onChange(e.target.value ? new Date(`${e.target.value}T12:00:00`) : null)
      }
    />
  ),
}));

function SnippetPreview() {
  const withPersonalKey = usePersonalKeyText();
  return (
    <pre data-testid="sdk-snippet">
      {withPersonalKey(
        'client = Client(api_key="<YOUR_API_KEY>", secret_key="<YOUR_SECRET_KEY>")',
      )}
    </pre>
  );
}

function renderWithQueryClient(ui) {
  const queryClient = new QueryClient({
    mutationCache: new MutationCache({ onError: handleError }),
    defaultOptions: { mutations: { retry: false } },
  });
  const result = render(
    <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>,
  );
  return {
    ...result,
    rerenderWithClient: (nextUi) =>
      result.rerender(
        <QueryClientProvider client={queryClient}>
          {nextUi}
        </QueryClientProvider>,
      ),
  };
}

describe("PersonalKeySnippet (real CreateApiKey + react-query)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.authState.user = { id: "user-1" };
    mocks.orgState.currentOrganizationId = "org-1";
    mocks.workspaceState.currentWorkspaceId = "ws-1";
    mocks.post.mockResolvedValue({
      data: {
        status: true,
        result: {
          key_id: "key-1",
          key_name: "sdk key",
          api_key: "pk-live-123",
          masked_api_key: "pk-***123",
          secret_key: "sk-live-456",
          masked_secret_key: "sk-***456",
          expires_at: null,
        },
      },
    });
  });

  it("creates a key via the real CreateApiKey dialog with zero error, shows the generated key, and fills the SDK snippet", async () => {
    renderWithQueryClient(
      <PersonalKeySnippet active>
        <PersonalKeyControl />
        <SnippetPreview />
      </PersonalKeySnippet>,
    );

    expect(screen.getByTestId("sdk-snippet").textContent).toBe(
      'client = Client(api_key="<YOUR_API_KEY>", secret_key="<YOUR_SECRET_KEY>")',
    );
    expect(mocks.post).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Create API key" }));

    const nameInput = await screen.findByRole("textbox", { name: /Key name/ });
    fireEvent.change(nameInput, { target: { value: "sdk key" } });
    fireEvent.click(screen.getByRole("button", { name: "Next" }));

    await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
    expect(mocks.post).toHaveBeenCalledWith(
      "/accounts/key/generate_secret_key/",
      { key_name: "sdk key" },
    );

    // Real CreateApiKey succeeds with zero error toast and displays the generated keys.
    expect(await screen.findByText(/Key.s Generated/)).toBeInTheDocument();
    expect(screen.getByLabelText("API key")).toHaveValue("pk-***123");
    expect(screen.getByLabelText("Secret key")).toHaveValue("sk-***456");
    expect(enqueueSnackbar).not.toHaveBeenCalled();

    // SDK snippet is populated with the newly created key pair.
    await waitFor(() =>
      expect(screen.getByTestId("sdk-snippet").textContent).toBe(
        'client = Client(api_key="pk-live-123", secret_key="sk-live-456")',
      ),
    );

    // Closing the dialog keeps the filled snippet until Forget key is clicked.
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(screen.getByTestId("sdk-snippet").textContent).toBe(
      'client = Client(api_key="pk-live-123", secret_key="sk-live-456")',
    );

    fireEvent.click(await screen.findByRole("button", { name: "Forget key" }));
    expect(screen.getByTestId("sdk-snippet").textContent).toBe(
      'client = Client(api_key="<YOUR_API_KEY>", secret_key="<YOUR_SECRET_KEY>")',
    );
  });

  it("drops the key when active becomes false or tenant context changes", async () => {
    const { rerenderWithClient } = renderWithQueryClient(
      <PersonalKeySnippet active>
        <PersonalKeyControl />
        <SnippetPreview />
      </PersonalKeySnippet>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Create API key" }));
    fireEvent.change(await screen.findByRole("textbox", { name: /Key name/ }), {
      target: { value: "sdk key" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await waitFor(() =>
      expect(screen.getByTestId("sdk-snippet").textContent).toContain(
        "pk-live-123",
      ),
    );

    rerenderWithClient(
      <PersonalKeySnippet active={false}>
        <PersonalKeyControl />
        <SnippetPreview />
      </PersonalKeySnippet>,
    );
    expect(screen.getByTestId("sdk-snippet").textContent).toBe(
      'client = Client(api_key="<YOUR_API_KEY>", secret_key="<YOUR_SECRET_KEY>")',
    );

    rerenderWithClient(
      <PersonalKeySnippet active>
        <PersonalKeyControl />
        <SnippetPreview />
      </PersonalKeySnippet>,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Create API key" }),
    );
    fireEvent.change(await screen.findByRole("textbox", { name: /Key name/ }), {
      target: { value: "sdk key 2" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await waitFor(() =>
      expect(screen.getByTestId("sdk-snippet").textContent).toContain(
        "pk-live-123",
      ),
    );

    mocks.orgState.currentOrganizationId = "org-2";
    rerenderWithClient(
      <PersonalKeySnippet active>
        <PersonalKeyControl />
        <SnippetPreview />
      </PersonalKeySnippet>,
    );
    expect(screen.getByTestId("sdk-snippet").textContent).toBe(
      'client = Client(api_key="<YOUR_API_KEY>", secret_key="<YOUR_SECRET_KEY>")',
    );
  });

  it("resolves via AddSDKModal glob import instead of falling back to FallbackKeySnippet", () => {
    const modules = import.meta.glob(
      "/src/sections/keys/view/PersonalKeySnippet.{js,jsx,ts,tsx}",
      { eager: true },
    );
    const resolved = Object.values(modules)[0];
    expect(resolved?.default).toBe(PersonalKeySnippet);
    expect(resolved?.PersonalKeyControl).toBe(PersonalKeyControl);
  });
});

import { beforeEach, afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import { enqueueSnackbar } from "notistack";
import CreateApiKey from "../CreateApiKey";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  copyText: vi.fn(),
  notify: vi.fn(),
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
    HOST_API: "https://api.example.test",
    RUNTIME_CONFIG_MISSING: false,
  };
});
vi.mock("src/sections/omega/code/clipboard", () => ({
  copyText: mocks.copyText,
}));
vi.mock("src/sections/common/ux/toast", () => ({
  notify: mocks.notify,
  default: mocks.notify,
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
vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid="icon" data-icon={icon} />,
}));

const reveal = async () => {
  const queryClient = new QueryClient();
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

const press = async (name) => {
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name }));
  });
};

describe("copy feedback on the key dialog buttons", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.copyText.mockResolvedValue(true);
    mocks.post.mockResolvedValue({
      data: {
        status: true,
        result: { api_key: "apikey1", secret_key: "secret1" },
      },
    });
  });
  afterEach(() => vi.useRealTimers());

  it.each([
    "Copy API key",
    "Copy Secret key",
    "Copy API base URL",
    "Copy export snippet",
  ])("%s shows Copied on the button and no toast", async (name) => {
    await reveal();
    const button = screen.getByRole("button", { name });
    expect(button).not.toHaveTextContent("Copied");
    await press(name);
    expect(button).toHaveTextContent("Copied");
    expect(button.querySelector("[data-icon='mdi:check']")).not.toBeNull();
    // Inline confirmation only: a toast would cover the dialog's own fields.
    expect(mocks.notify).not.toHaveBeenCalled();
  });

  it.each([
    "Copy API key",
    "Copy Secret key",
    "Copy API base URL",
    "Copy export snippet",
  ])("%s keeps one width in every state", async (name) => {
    await reveal();
    const button = screen.getByRole("button", { name });
    const before = getComputedStyle(button).width;
    expect(before).toMatch(/^\d+(\.\d+)?px$/);
    await press(name);
    expect(button).toHaveTextContent("Copied");
    expect(getComputedStyle(button).width).toBe(before);
  });

  it("the three key inputs end at the same x: their Copy buttons share a width", async () => {
    await reveal();
    const widths = ["Copy API key", "Copy Secret key", "Copy API base URL"].map(
      (n) => getComputedStyle(screen.getByRole("button", { name: n })).width,
    );
    expect(new Set(widths).size).toBe(1);
  });

  it("Copied reads as confirmed: a success colour, not grey", async () => {
    await reveal();
    const button = screen.getByRole("button", { name: "Copy API key" });
    const idle = getComputedStyle(button).color;
    await press("Copy API key");
    const done = getComputedStyle(button).color;
    expect(done).not.toBe(idle);
    expect(button.className).toContain("MuiButton-colorSuccess");
  });

  it("returns to the Copy label after 2 s", async () => {
    await reveal();
    vi.useFakeTimers();
    await press("Copy API base URL");
    const button = screen.getByRole("button", { name: "Copy API base URL" });
    expect(button).toHaveTextContent("Copied");
    act(() => vi.advanceTimersByTime(1900));
    expect(button).toHaveTextContent("Copied");
    act(() => vi.advanceTimersByTime(200));
    expect(button).not.toHaveTextContent("Copied");
    expect(button).toHaveTextContent("Copy");
  });

  it("no longer prints a Copied line at the bottom of the dialog", async () => {
    await reveal();
    await press("Copy API key");
    expect(screen.queryByRole("status")?.textContent || "").not.toMatch(
      /Copied/,
    );
  });

  it("shows no Copied state when the copy fails", async () => {
    mocks.copyText.mockResolvedValue(false);
    await reveal();
    await press("Copy API key");
    expect(
      screen.getByRole("button", { name: "Copy API key" }),
    ).not.toHaveTextContent("Copied");
    expect(screen.getByText(/Copy failed/)).toBeInTheDocument();
    expect(mocks.notify).not.toHaveBeenCalledWith(
      expect.anything(),
      expect.objectContaining({ variant: "success" }),
    );
  });
});

describe("Copy buttons on the saved key dialog line up", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.copyText.mockResolvedValue(true);
    mocks.post.mockResolvedValue({
      data: {
        status: true,
        result: { api_key: "apikey1", secret_key: "secret1" },
      },
    });
  });

  it("the export snippet's Copy sits beside its field, like the others", async () => {
    await reveal();
    const field = screen.getByLabelText("Shell environment");
    const button = screen.getByRole("button", { name: "Copy export snippet" });
    // Same row as the field: the button's own row holds the field too.
    expect(button.parentElement.contains(field)).toBe(true);
    expect(button).toHaveTextContent(/^Copy$/);
  });

  it("all four Copy buttons share one width, so they form one column", async () => {
    await reveal();
    const widths = [
      "Copy API key",
      "Copy Secret key",
      "Copy API base URL",
      "Copy export snippet",
    ].map(
      (n) => getComputedStyle(screen.getByRole("button", { name: n })).width,
    );
    expect(new Set(widths).size).toBe(1);
  });

  it("shows the copied state in the dialog without any toast", async () => {
    await reveal();
    for (const name of [
      "Copy API key",
      "Copy Secret key",
      "Copy API base URL",
      "Copy export snippet",
    ]) {
      await press(name);
      expect(screen.getByRole("button", { name })).toHaveTextContent("Copied");
    }
    expect(mocks.notify).not.toHaveBeenCalled();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });
});

describe("key values in the dialog", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.copyText.mockResolvedValue(true);
    mocks.post.mockResolvedValue({
      data: {
        status: true,
        result: {
          api_key: "ak_0123456789abcdef0123456789abcdef0123456789abcdef",
          secret_key: "sk_0123456789abcdef0123456789abcdef0123456789abcdef",
        },
      },
    });
  });

  it.each(["API key", "Secret key"])(
    "%s wraps its whole value instead of clipping it",
    async (label) => {
      await reveal();
      const field = screen.getByLabelText(label);
      expect(field.tagName).toBe("TEXTAREA");
      expect(getComputedStyle(field).wordBreak).toBe("break-all");
      expect(getComputedStyle(field).fontFamily).toMatch(/mono/i);
    },
  );
});

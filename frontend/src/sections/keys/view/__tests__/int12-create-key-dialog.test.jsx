// The create dialog uses the same name as the page action ("Create API
// key") for its title and its submit button, its primary buttons are the
// purple primary used on pages, and the Access label reads as a live label,
// not a disabled one.
import { describe, expect, it, vi } from "vitest";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import CreateApiKey from "../CreateApiKey";
import KeysEmptyState from "../KeysEmptyState";

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn() },
  endpoints: {
    keys: { generateSecretKey: "/accounts/key/generate_secret_key/" },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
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
vi.mock("@mui/x-date-pickers/DatePicker", () => {
  const DatePicker = ({ label }) => <input aria-label={label} />;
  DatePicker.propTypes = { label: PropTypes.string };
  return { DatePicker };
});

const renderDialog = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <CreateApiKey open onClose={vi.fn()} refreshGrid={vi.fn()} />
    </QueryClientProvider>,
  );

describe("Create API key dialog", () => {
  it("uses Create API key for its title and its submit button", () => {
    renderDialog();
    expect(
      screen.getByRole("heading", { name: /Create API key/ }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Create API key" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Create a personal key")).toBeNull();
    expect(screen.queryByText("Create a key")).toBeNull();
  });

  it("makes the submit the purple primary", () => {
    renderDialog();
    expect(screen.getByRole("button", { name: "Create API key" })).toHaveClass(
      "MuiButton-containedPrimary",
    );
  });

  it("shows the Access label in the primary text colour", () => {
    renderDialog();
    const label = screen.getByText("Access", { selector: "label" });
    // The dialog title is drawn in text.primary.
    const title = screen.getByRole("heading", { name: /API key/ });
    const titleText = title.querySelector("span") ?? title;
    expect(getComputedStyle(label).color).toBe(
      getComputedStyle(titleText).color,
    );
  });

  it("names the empty-state action Create API key", () => {
    render(<KeysEmptyState onCreate={vi.fn()} />);
    expect(
      screen.getByRole("button", { name: "Create API key" }),
    ).toBeInTheDocument();
  });
});

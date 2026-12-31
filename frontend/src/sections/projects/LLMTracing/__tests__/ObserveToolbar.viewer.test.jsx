// The Observe toolbar for a Viewer: what they may not save, share or start is
// off, with the reason; a Member keeps all of it.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import ObserveToolbar from "../ObserveToolbar";

vi.mock("src/components/custom-datepicker/DatePicker", () => ({
  default: () => null,
}));
vi.mock("../TraceFilterPanel", () => ({ default: () => null }));
vi.mock("../tabStore", () => ({
  useTabStoreShallow: (selector) => selector({ openCreateModal: vi.fn() }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const why = (action) =>
  `Viewers can't ${action}. Ask a workspace admin for Member access.`;

const show = (role, props = {}) => {
  const handlers = {
    onSetDefaultView: vi.fn(),
    onSaveView: vi.fn(),
    onAddEvals: vi.fn(),
    onInstantEval: vi.fn(),
    onBulkAction: vi.fn(),
  };
  render(
    <AuthContext.Provider
      value={{ user: {}, authenticated: Boolean(role), role }}
    >
      <ObserveToolbar
        inline
        mode="traces"
        columns={[]}
        isFilterOpen={false}
        canSaveView
        {...handlers}
        {...props}
      />
    </AuthContext.Provider>,
  );
  return handlers;
};

const setPhone = (phone) => {
  window.matchMedia = (query) => ({
    matches: phone && query.includes("max-width"),
    media: query,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
  });
};
const originalMatchMedia = window.matchMedia;
beforeEach(() => setPhone(false));
afterEach(() => {
  window.matchMedia = originalMatchMedia;
});

const READERS = [
  "Viewer",
  "workspace_viewer",
  "Operator",
  "workspace_operator",
];

describe.each(READERS)("for a %s", (role) => {
  it("Display > Share with project is off, with the reason", () => {
    const { onSetDefaultView } = show(role);
    fireEvent.click(screen.getByRole("button", { name: "Display" }));

    const share = screen.getByRole("button", { name: "Share with project" });
    expect(share).toHaveAttribute("aria-disabled", "true");
    expect(share).toHaveAttribute("title", why("save or share views"));
    fireEvent.click(share);
    expect(onSetDefaultView).not.toHaveBeenCalled();
  });

  it("Evaluate > Add evaluators is off, with the reason in place of its detail", () => {
    const { onAddEvals } = show(role);
    fireEvent.click(screen.getByRole("button", { name: "Evaluate" }));

    const add = screen.getByRole("menuitem", { name: /Add evaluators/ });
    expect(add).toHaveAttribute("aria-disabled", "true");
    expect(within(add).getByText(why("add evaluators"))).toBeInTheDocument();
    fireEvent.click(add);
    expect(onAddEvals).not.toHaveBeenCalled();
    expect(
      screen.getByRole("menuitem", { name: /Ask a question/ }),
    ).not.toHaveAttribute("aria-disabled");
  });

  it("Save view is not offered, like Create new view beside it", () => {
    show(role);
    expect(screen.queryByRole("button", { name: "Save view" })).toBeNull();
  });

  it("says the same in the phone's options sheet", () => {
    setPhone(true);
    show(role);
    fireEvent.click(screen.getByRole("button", { name: "More view actions" }));

    const sheet = screen.getByRole("dialog");
    const add = within(sheet).getByRole("button", { name: /Add evaluators/ });
    expect(add).toHaveAttribute("aria-disabled", "true");
    expect(add).toHaveTextContent(why("add evaluators"));
    expect(within(sheet).queryByText("Save view")).toBeNull();
  });

  it("a selection's Move to dataset, Add tags and Add to queue are off", () => {
    const { onBulkAction } = show(role, { selectedCount: 2 });
    fireEvent.click(screen.getByRole("button", { name: "Actions" }));

    for (const [name, action] of [
      ["Move to dataset", "move rows to a dataset"],
      ["Add tags", "add tags"],
      ["Add to annotation queue", "add to an annotation queue"],
    ]) {
      const entry = screen.getByRole("menuitem", { name });
      expect(entry).toHaveAttribute("aria-disabled", "true");
      expect(entry).toHaveAttribute("title", why(action));
      fireEvent.click(entry);
    }
    expect(onBulkAction).not.toHaveBeenCalled();
  });
});

// Without a role the account is still loading: nothing is held back.
describe.each([
  "Owner",
  "Admin",
  "Member",
  "workspace_admin",
  "workspace_member",
  undefined,
])("for somebody who may write (role %s)", (role) => {
  it("shares and saves views and adds evaluators", () => {
    const calls = show(role);
    fireEvent.click(screen.getByRole("button", { name: "Save view" }));
    expect(calls.onSaveView).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Evaluate" }));
    fireEvent.click(screen.getByRole("menuitem", { name: /Add evaluators/ }));
    expect(calls.onAddEvals).toHaveBeenCalledTimes(1);
    fireEvent.click(
      screen.getByRole("button", { name: "Display", hidden: true }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Share with project" }));
    expect(calls.onSetDefaultView).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/^Viewers can't/)).toBeNull();
  });

  it("moves a selection to a dataset", () => {
    const { onBulkAction } = show(role, { selectedCount: 2 });
    fireEvent.click(screen.getByRole("button", { name: "Actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Move to dataset" }));
    expect(onBulkAction).toHaveBeenCalledWith("dataset", expect.any(Object));
  });
});

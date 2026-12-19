import React, { useContext } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";

const mockAuthState = { user: { id: "user-1" } };
const mockOrgState = { currentOrganizationId: "org-1" };
const mockWorkspaceState = { currentWorkspaceId: "ws-1" };

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => mockAuthState,
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => mockOrgState,
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => mockWorkspaceState,
}));

vi.mock("src/sections/keys/view/CreateApiKey", () => ({
  default: function MockCreateApiKey({ open, onClose, onCreated }) {
    if (!open) return null;
    return (
      <div data-testid="mock-create-api-key">
        <button
          type="button"
          onClick={() => {
            onCreated({ apiKey: "pk-test-key", secretKey: "sk-test-secret" });
            onClose();
          }}
        >
          Confirm mock key
        </button>
      </div>
    );
  },
}));

import PersonalKeySnippet, { PersonalKeyControl } from "../PersonalKeySnippet";
import { PersonalKeyContext } from "src/components/personal-key-snippet-context";

function PairReader() {
  const ctx = useContext(PersonalKeyContext);
  return (
    <div data-testid="pair-state">
      {ctx?.pair ? `${ctx.pair.apiKey}:${ctx.pair.secretKey}` : "placeholder"}
    </div>
  );
}

describe("PersonalKeySnippet", () => {
  beforeEach(() => {
    mockAuthState.user = { id: "user-1" };
    mockOrgState.currentOrganizationId = "org-1";
    mockWorkspaceState.currentWorkspaceId = "ws-1";
  });

  it("renders placeholders on mount without creating a key, then fills and clears on user action", () => {
    render(
      <PersonalKeySnippet active>
        <PersonalKeyControl />
        <PairReader />
      </PersonalKeySnippet>,
    );

    expect(screen.getByTestId("pair-state").textContent).toBe("placeholder");
    expect(screen.queryByTestId("mock-create-api-key")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Create API key" }));
    expect(screen.getByTestId("mock-create-api-key")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Confirm mock key" }));
    expect(screen.getByTestId("pair-state").textContent).toBe(
      "pk-test-key:sk-test-secret",
    );

    fireEvent.click(screen.getByRole("button", { name: "Forget key" }));
    expect(screen.getByTestId("pair-state").textContent).toBe("placeholder");
  });

  it("drops the key when active becomes false or tenant context changes", () => {
    const { rerender } = render(
      <PersonalKeySnippet active>
        <PersonalKeyControl />
        <PairReader />
      </PersonalKeySnippet>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Create API key" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm mock key" }));
    expect(screen.getByTestId("pair-state").textContent).toBe(
      "pk-test-key:sk-test-secret",
    );

    rerender(
      <PersonalKeySnippet active={false}>
        <PersonalKeyControl />
        <PairReader />
      </PersonalKeySnippet>,
    );
    expect(screen.getByTestId("pair-state").textContent).toBe("placeholder");

    rerender(
      <PersonalKeySnippet active>
        <PersonalKeyControl />
        <PairReader />
      </PersonalKeySnippet>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Create API key" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm mock key" }));
    expect(screen.getByTestId("pair-state").textContent).toBe(
      "pk-test-key:sk-test-secret",
    );

    mockOrgState.currentOrganizationId = "org-2";
    rerender(
      <PersonalKeySnippet active>
        <PersonalKeyControl />
        <PairReader />
      </PersonalKeySnippet>,
    );
    expect(screen.getByTestId("pair-state").textContent).toBe("placeholder");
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

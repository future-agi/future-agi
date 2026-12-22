/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, renderHook } from "@testing-library/react";
import { useKeyRevocation } from "../useKeyRevocation";
import ProviderCards from "../../providers/ProviderCards";

let mockOrgLevel = 1;
const mockUserId = "user-viewer-1";
const mockOrgId = "org-1";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { id: mockUserId },
  }),
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: mockOrgLevel,
    currentOrganizationId: mockOrgId,
    isReady: true,
  }),
}));

vi.mock("../../components/icons", () => ({
  FaIcon: ({ name }) => <span data-testid={`icon-${name}`} />,
  GatewayIcon: ({ name }) => <span data-testid={`gw-icon-${name}`} />,
}));

describe("Gateway Viewer read-only controls", () => {
  beforeEach(() => {
    mockOrgLevel = 1;
  });

  it("denies key revocation for Viewer (orgLevel 1) even on their own key", () => {
    const ownKey = {
      id: "key-1",
      status: "active",
      organization: mockOrgId,
      user: mockUserId,
    };
    const otherKey = {
      id: "key-2",
      status: "active",
      organization: mockOrgId,
      user: "user-owner-1",
    };

    mockOrgLevel = 1;
    const { result: viewerResult } = renderHook(() => useKeyRevocation());
    expect(viewerResult.current.canRevoke(ownKey)).toBe(false);
    expect(viewerResult.current.canRevoke(otherKey)).toBe(false);

    mockOrgLevel = 3;
    const { result: memberResult } = renderHook(() => useKeyRevocation());
    expect(memberResult.current.canRevoke(ownKey)).toBe(true);
    expect(memberResult.current.canRevoke(otherKey)).toBe(false);

    mockOrgLevel = 8;
    const { result: adminResult } = renderHook(() => useKeyRevocation());
    expect(adminResult.current.canRevoke(ownKey)).toBe(true);
    expect(adminResult.current.canRevoke(otherKey)).toBe(true);
  });

  it("disables Edit and Remove provider actions when canWrite is false (Viewer)", () => {
    const rows = [
      {
        name: "openai",
        displayName: "OpenAI",
        source: "byok",
        status: "healthy",
        models: ["model-a"],
        config: { provider: "openai" },
      },
    ];
    render(
      <ProviderCards
        rows={rows}
        canWrite={false}
        onOpen={vi.fn()}
        onEdit={vi.fn()}
        onRemove={vi.fn()}
      />,
    );
    expect(
      screen.getByRole("button", { name: "Edit provider openai" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Remove provider openai" }),
    ).toBeDisabled();
  });
});

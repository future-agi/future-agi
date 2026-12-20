import React from "react";
import { describe, it, expect, beforeEach, vi } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";

const h = vi.hoisted(() => ({ get: vi.fn(), auth: null }));

vi.mock("src/utils/axios", () => ({
  default: {
    defaults: { headers: { common: {} } },
    get: h.get,
    post: vi.fn(),
  },
  endpoints: {
    organizations: {
      switch: "/organizations/switch/",
      list: "/organizations/",
    },
  },
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => h.auth }));

import { OrganizationProvider, useOrganization } from "../OrganizationContext";

const wrapper = ({ children }) => (
  <OrganizationProvider>{children}</OrganizationProvider>
);

const setUser = (user) => {
  h.auth = { user, authenticated: true, loading: false };
};

beforeEach(() => {
  sessionStorage.clear();
  h.get.mockReset();
  h.get.mockResolvedValue({
    data: {
      result: {
        organizations: [{ id: "org-a", name: "A", is_selected: true }],
      },
    },
  });
});

describe("OrganizationProvider with the waitlist gate", () => {
  it("skips the org list for a gated user and is ready", async () => {
    setUser({ id: 1, waitlist_status: "waitlisted" });

    const { result } = renderHook(() => useOrganization(), { wrapper });

    await waitFor(() => expect(result.current.isReady).toBe(true));
    expect(h.get).not.toHaveBeenCalled();
    expect(result.current.currentOrganizationId).toBeNull();
  });

  it("seeds from the org list once the refreshed user is let in", async () => {
    setUser({ id: 1, waitlist_status: "priority_review" });
    const { result, rerender } = renderHook(() => useOrganization(), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isReady).toBe(true));
    expect(h.get).not.toHaveBeenCalled();

    setUser({ id: 1, waitlist_status: "granted" });
    rerender();

    await waitFor(() =>
      expect(result.current.currentOrganizationId).toBe("org-a"),
    );
    expect(h.get).toHaveBeenCalledTimes(1);
    expect(h.get).toHaveBeenCalledWith("/organizations/");
  });

  it("seeds from the org list for a user who is not gated", async () => {
    setUser({ id: 1, waitlist_status: null });

    const { result } = renderHook(() => useOrganization(), { wrapper });

    await waitFor(() =>
      expect(result.current.currentOrganizationId).toBe("org-a"),
    );
    expect(h.get).toHaveBeenCalledTimes(1);
    expect(result.current.isReady).toBe(true);
  });
});

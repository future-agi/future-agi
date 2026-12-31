/* eslint-disable react/prop-types */
import React from "react";
import { renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { useReadOnly } from "../useConnect";

const readOnlyFor = (role) =>
  renderHook(() => useReadOnly(), {
    wrapper: ({ children }) => (
      <AuthContext.Provider value={{ role }}>{children}</AuthContext.Provider>
    ),
  }).result.current;

describe("useReadOnly", () => {
  it.each(["Viewer", "workspace_viewer", "Operator", "workspace_operator"])(
    "holds %s to reading, as the server's write check does",
    (role) => {
      expect(readOnlyFor(role)).toBe(true);
    },
  );

  it.each(["Owner", "Admin", "Member", "workspace_member", "workspace_admin"])(
    "lets %s change things",
    (role) => {
      expect(readOnlyFor(role)).toBe(false);
    },
  );
});

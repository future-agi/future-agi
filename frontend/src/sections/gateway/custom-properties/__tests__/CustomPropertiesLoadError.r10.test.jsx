import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import CustomPropertySection from "../CustomPropertySection";

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const state = vi.hoisted(() => ({ error: null, refetch: null }));

vi.mock("../hooks/useCustomProperties", () => ({
  useCustomProperties: () => ({
    data: undefined,
    isLoading: false,
    error: state.error,
    refetch: state.refetch,
  }),
  useCreateCustomProperty: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateCustomProperty: () => ({ mutate: vi.fn(), isPending: false }),
  useDeleteCustomProperty: () => ({ mutate: vi.fn(), isPending: false }),
}));

function renderPage() {
  return render(
    <HelmetProvider>
      <CustomPropertySection />
    </HelmetProvider>,
  );
}

beforeEach(() => {
  state.error = new Error("Network Error");
  state.refetch = vi.fn();
});

describe("Custom properties when the list fails to load", () => {
  it("explains the failure in a plain sentence, not the raw request error", () => {
    renderPage();
    expect(
      screen.getByText("Couldn't load custom properties"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Check your connection, then try again."),
    ).toBeInTheDocument();
    expect(screen.queryByText("Network Error")).not.toBeInTheDocument();
  });

  it("offers Try again, which reloads the list", async () => {
    renderPage();
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(state.refetch).toHaveBeenCalledTimes(1);
  });

  it("blames the connection only when the request never reached the server", () => {
    state.error = {
      message: "Network Error",
      statusCode: undefined,
      transportCode: "ERR_NETWORK",
    };
    renderPage();
    expect(
      screen.getByText("Check your connection, then try again."),
    ).toBeInTheDocument();
    expect(screen.queryByText("Network Error")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again" })).toBeVisible();
  });

  it("does not blame the connection when the server answered with a failure", () => {
    state.error = {
      message: "Internal server error",
      statusCode: 500,
      transportCode: "ERR_BAD_RESPONSE",
    };
    renderPage();
    expect(
      screen.getByText("The list didn't load. Try again."),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Check your connection, then try again."),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/500/)).not.toBeInTheDocument();
    expect(screen.queryByText("Internal server error")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again" })).toBeVisible();
    expect(
      screen.queryByRole("button", { name: "Add property" }),
    ).not.toBeInTheDocument();
  });

  it("says the user has no access when the server refuses the list", () => {
    state.error = {
      message: "You do not have permission to perform this action.",
      statusCode: 403,
      transportCode: "ERR_BAD_REQUEST",
    };
    renderPage();
    expect(
      screen.getByText("You don't have access to custom properties."),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Check your connection, then try again."),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/403/)).not.toBeInTheDocument();
    expect(
      screen.queryByText("You do not have permission to perform this action."),
    ).not.toBeInTheDocument();
  });

  it("does not offer Add property while the list is unavailable", () => {
    renderPage();
    expect(
      screen.queryByRole("button", { name: "Add property" }),
    ).not.toBeInTheDocument();
  });
});

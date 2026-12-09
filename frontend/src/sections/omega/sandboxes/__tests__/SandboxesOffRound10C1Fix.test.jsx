import React from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { SnackbarProvider } from "notistack";
import { expect, it, vi } from "vitest";

import { SettingsContext } from "src/components/settings/context/settings-context";
import { paths } from "src/routes/paths";
import ThemeProvider from "src/theme";

import { CopyRequest } from "../components/OffActions";
import SandboxErrorState from "../components/SandboxErrorState";

// Load the new diagnostics only for their own test so the page regressions
// still run on r9, before the diagnostic was introduced.
const copies = import.meta.glob("../lib/offStateCopy.js");

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ isReady: true, currentOrganizationId: "org-a" }),
}));
vi.mock("src/hooks/useDeploymentMode", async (importOriginal) => ({
  ...(await importOriginal()),
  useDeploymentMode: () => ({ isSuccess: true, mode: "oss" }),
}));
vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({
    authenticated: true,
    user: { id: "user-a", org_level: 15 },
  }),
  useSafeAuthContext: () => ({
    authenticated: true,
    user: { id: "user-a", org_level: 15 },
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceDisplayName: "Acme Labs" }),
}));

const stockMessage = "Service unavailable.";
const unrecognizedMessage = "Service unavailable. Basic Zm9vOmJhcg==";
const offError = (message) => ({
  state: "unavailable",
  status: 503,
  code: "sandboxes_unavailable",
  message,
});

function renderThemed(node) {
  return render(
    <SettingsContext.Provider
      value={{
        themeMode: "light",
        themeDirection: "ltr",
        themeContrast: "default",
      }}
    >
      <ThemeProvider>
        <SnackbarProvider preventDuplicate>{node}</SnackbarProvider>
      </ThemeProvider>
    </SettingsContext.Provider>,
  );
}

function expectUpdates() {
  expect(
    screen
      .getAllByRole("link", { name: /Updates/i })
      .map((link) => link.getAttribute("href")),
  ).toContain(paths.dashboard.settings.updates);
}

it("shares only recognized 503 messages in the diagnostic and its clipboard text", async () => {
  const { olderServerDiagnostic, olderServerDetailsText } =
    (await copies["../lib/offStateCopy.js"]?.()) ?? {};
  expect(olderServerDiagnostic).toBeTypeOf("function");
  const cases = [
    [unrecognizedMessage, "Not available to share"],
    ["The maintenance contact is Alice.", "Not available to share"],
    ["  SERVICE UNAVAILABLE  ", stockMessage],
    [undefined, "Not reported by the server"],
  ];
  for (const [message, expected] of cases) {
    const facts = offError(message);
    expect(olderServerDiagnostic(facts)).toContainEqual({
      label: "Server message",
      value: expected,
    });
    expect(olderServerDetailsText(facts)).toContain(
      `Server message: ${expected}\n`,
    );
    expect(olderServerDetailsText(facts)).not.toMatch(/Zm9vOmJhcg|Alice/);
  }
});

it("keeps Updates for generic off responses regardless of the displayed heading", () => {
  for (const message of [
    "Sandboxes aren't available on this deployment.",
    "Sandboxes are unavailable on this deployment.",
  ]) {
    const view = renderThemed(
      <SandboxErrorState error={offError(message)} canEdit />,
    );
    expectUpdates();
    view.unmount();
  }
});

it("does not treat unrecognized 503 prose as a reason to show on the page", () => {
  renderThemed(
    <SandboxErrorState error={offError(unrecognizedMessage)} canEdit />,
  );
  expect(screen.queryByText(/Zm9vOmJhcg/)).not.toBeInTheDocument();
  expectUpdates();
});

it("keeps one styled confirmation visible when the same request is copied again", async () => {
  const original = Object.getOwnPropertyDescriptor(navigator, "clipboard");
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText },
  });
  try {
    const toast = "Copied the request for Acme Labs.";
    renderThemed(<CopyRequest label="Copy" toast={toast} />);
    const copy = screen.getByRole("button", { name: "Copy" });
    await act(async () => fireEvent.click(copy));
    await act(async () => fireEvent.click(copy));
    expect(writeText).toHaveBeenCalledTimes(2);
    const confirmations = screen.getAllByText(toast);
    expect(confirmations).toHaveLength(1);
    expect(confirmations[0]).toHaveClass("MuiTypography-s2");
  } finally {
    if (original) Object.defineProperty(navigator, "clipboard", original);
    else delete navigator.clipboard;
  }
});

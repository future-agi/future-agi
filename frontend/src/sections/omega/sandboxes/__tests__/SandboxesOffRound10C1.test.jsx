import React from "react";
import {
  act,
  fireEvent,
  render as rtlRender,
  renderHook,
  screen,
  within,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { SettingsContext } from "src/components/settings/context/settings-context";
import ThemeProvider from "src/theme";

import * as offActions from "../components/OffActions";
import { OFF_LINE_MEMBER, OFF_REASON_TITLE, OFF_TITLE } from "../lib/offerCopy";

// Load each new module only in its tests, so the other tests still run at r9.
const copyModules = import.meta.glob("../lib/{offStateCopy,recipients}.js");
const loadCopy = (name) => copyModules[`../lib/${name}.js`]?.() ?? {};

const { enqueueSnackbar, useWorkspace } = vi.hoisted(() => ({
  enqueueSnackbar: vi.fn(),
  useWorkspace: vi.fn(),
}));

vi.mock("notistack", () => ({ useSnackbar: () => ({ enqueueSnackbar }) }));
vi.mock("src/contexts/WorkspaceContext", () => ({ useWorkspace }));

const at = new Date("2026-11-27T14:32:05.000Z");
const unavailable = {
  workspaceName: "Acme Labs",
  status: 503,
  code: "sandboxes_unavailable",
  message: "Service unavailable.",
  checkedAt: at,
  page: "/dashboard/sandboxes?workspace=internal-123#private",
};

function render(node) {
  return rtlRender(
    <SettingsContext.Provider
      value={{
        themeMode: "light",
        themeDirection: "ltr",
        themeContrast: "default",
      }}
    >
      <ThemeProvider>{node}</ThemeProvider>
    </SettingsContext.Provider>,
  );
}

function stubClipboard() {
  const original = Object.getOwnPropertyDescriptor(navigator, "clipboard");
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText },
  });
  return {
    writeText,
    restore() {
      if (original) Object.defineProperty(navigator, "clipboard", original);
      else delete navigator.clipboard;
    },
  };
}

afterEach(() => {
  vi.clearAllMocks();
  vi.useRealTimers();
});

describe("R10 C1: shared off-state words and actions", () => {
  it("names both admin roles and their copy actions", async () => {
    const {
      WORKSPACE_ADMIN,
      workspaceAdminWho,
      DEPLOYMENT_ADMIN,
      DEPLOYMENT_ADMIN_WHO,
      COPY_ACTIONS,
    } = await loadCopy("recipients");
    expect(WORKSPACE_ADMIN).toBe("your workspace admin");
    expect(workspaceAdminWho("Acme Labs")).toBe(
      "an Owner or Admin of Acme Labs",
    );
    expect(workspaceAdminWho()).toBe("an Owner or Admin of this workspace");
    expect(DEPLOYMENT_ADMIN).toBe("your deployment admin");
    expect(DEPLOYMENT_ADMIN_WHO).toBe(
      "the person who runs Future AGI for your organization, often your IT or platform team",
    );
    expect(Object.values(COPY_ACTIONS)).toEqual([
      {
        label: "Copy request for your workspace admin",
        toast: "Request copied. Paste it to your workspace admin.",
      },
      {
        label: "Copy request for your deployment admin",
        toast: "Request copied. Paste it to your deployment admin.",
      },
      {
        label: "Copy details for your deployment admin",
        toast: "Details copied. Paste them to your deployment admin.",
      },
    ]);
  });

  it("takes the display name first, then the workspace name, then no name", () => {
    useWorkspace.mockReturnValue({
      currentWorkspaceDisplayName: "Acme Labs",
      currentWorkspaceName: "acme",
    });
    expect(offActions.useWorkspaceName).toBeTypeOf("function");
    const { result, rerender } = renderHook(offActions.useWorkspaceName);
    expect(result.current).toBe("Acme Labs");
    useWorkspace.mockReturnValue({ currentWorkspaceName: "acme" });
    rerender();
    expect(result.current).toBe("acme");
    useWorkspace.mockReturnValue({});
    rerender();
    expect(result.current).toBeNull();
  });

  it("previews the recipient and the exact text written to the clipboard", async () => {
    useWorkspace.mockReturnValue({ currentWorkspaceDisplayName: "Acme Labs" });
    const clipboard = stubClipboard();
    try {
      const request = vi.fn(
        (name) => `Could you check Sandboxes for ${name}?\nThey are off.`,
      );
      render(
        <offActions.CopyRequest
          preview
          recipient="an Owner or Admin of Acme Labs"
          request={request}
        />,
      );
      const preview = screen.getByRole("group", { name: "Request preview" });
      expect(
        within(preview).getByText("For: an Owner or Admin of Acme Labs"),
      ).toBeVisible();
      const body = within(preview).getByText(/Could you check Sandboxes/);
      const button = screen.getByRole("button", {
        name: "Copy request for your workspace admin",
      });
      expect(
        preview.compareDocumentPosition(button) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      fireEvent.click(button);
      await screen.findByRole("button", { name: "Copied" });
      expect(request).toHaveBeenCalledTimes(1);
      expect(clipboard.writeText).toHaveBeenCalledWith(body.textContent);
      expect(body.textContent).toBe(
        "Could you check Sandboxes for Acme Labs?\nThey are off.",
      );
    } finally {
      clipboard.restore();
    }
  });

  it("keeps the outlined Copied state and both notification controls on one row", async () => {
    const clipboard = stubClipboard();
    try {
      render(<offActions.CopyRequest label="Copy" />);
      fireEvent.click(screen.getByRole("button", { name: "Copy" }));
      const button = await screen.findByRole("button", { name: "Copied" });
      expect(button).toHaveClass("MuiButton-outlined");
      expect(button).toHaveAttribute("data-copied", "true");
      expect(button).toBeEnabled();
      expect(
        button.querySelector("[data-testid=label-sizer]"),
      ).toHaveTextContent("Copy");
      const [message, options] = enqueueSnackbar.mock.lastCall;
      expect(options).toMatchObject({
        variant: "success",
        style: { flexWrap: "nowrap" },
      });
      expect(message.props).toMatchObject({
        variant: "s2",
        children: "Request copied. Paste it to your workspace admin.",
      });
    } finally {
      clipboard.restore();
    }
  });

  it("announces a failed check with a warning icon, facts, and a next step", () => {
    const result = {
      title: "Still unavailable",
      checked:
        "Checked the Sandboxes service on 27 November 2026 at 14:32:05 UTC",
      cause:
        "The service answered 503 Service unavailable. It did not say why.",
      next: "Open Updates to compare versions.",
    };
    const { CheckResult } = offActions;
    expect(CheckResult).toBeTypeOf("function");
    render(<CheckResult result={result} testId="check-result" />);
    const status = screen.getByRole("status");
    expect(status).toHaveAttribute("aria-live", "polite");
    expect(status).toHaveAttribute("data-testid", "check-result");
    expect(status.querySelector("svg")).toBeInTheDocument();
    Object.values(result).forEach((line) =>
      expect(within(status).getByText(line)).toBeVisible(),
    );
  });

  it("keeps the completed check time and replaces it on another answer", () => {
    vi.useFakeTimers({ now: at });
    const { result } = renderHook(offActions.useCheckedJustNow);
    expect(result.current.checkedAt).toBeNull();
    act(() => result.current.onChecked());
    expect(result.current.checkedAt).toEqual(at);
    act(() => vi.advanceTimersByTime(61_000));
    expect(result.current.checked).toBe(true);
    expect(result.current.checkedAt).toEqual(at);
    act(() => result.current.onChecking());
    expect(result.current.checked).toBe(false);
    act(() => result.current.onChecked());
    expect(result.current.checkedAt.toISOString()).toBe(
      "2026-11-27T14:33:06.000Z",
    );
  });

  it("says what was checked and when, and does not guess the cause of a 503", async () => {
    const { offCheckResult, formatCheckTime } = await loadCopy("offStateCopy");
    expect(formatCheckTime(at, { timeZone: "UTC" })).toBe("14:32:05 UTC");
    const makeResult = (cause, extras) =>
      offCheckResult({ cause, at, timeZone: "UTC", ...extras });
    const host = makeResult("noHost", { canEdit: true });
    expect(host.title).toBe("Still no sandbox host");
    expect(host.checked).toMatch(/sandbox setup.*2026.*14:32:05 UTC/i);
    expect(host.cause).toMatch(/no sandbox host is connected/i);
    expect(host.next).toMatch(/connect.*host/i);
    const reason = makeResult("reason", {
      reason: "Sandboxes are paused during an upgrade.",
    });
    expect(reason.cause).toContain("Sandboxes are paused during an upgrade.");
    expect(reason.next).toContain("your workspace admin");
    const service = makeResult("olderServer", {
      status: 503,
      canEdit: true,
      canOpenUpdates: true,
    });
    expect(service.checked).toMatch(/Sandboxes service.*14:32:05 UTC/);
    expect(service.cause).toMatch(/503 Service unavailable.*did not say why/i);
    expect(service.cause).not.toMatch(/host|version/i);
    expect(service.next).toMatch(/Open Updates/);
  });

  it("shares the diagnostic facts with the check time, without the query or fragment", async () => {
    const { olderServerDiagnostic, olderServerDetailsText } =
      await loadCopy("offStateCopy");
    const rows = olderServerDiagnostic(unavailable);
    expect(
      Object.fromEntries(rows.map(({ label, value }) => [label, value])),
    ).toEqual({
      "What was checked": "Sandboxes service for workspace Acme Labs",
      Answer: "The service responded.",
      Status: "503 Service unavailable (sandboxes_unavailable)",
      "Server message": "Service unavailable.",
      "Checked at": expect.stringMatching(/2026.*14:32:05 UTC/),
      Version: "Not reported by the server",
    });
    const details = olderServerDetailsText(unavailable);
    rows.forEach(({ label, value }) =>
      expect(details).toContain(`${label}: ${value}`),
    );
    expect(details).toContain(at.toISOString());
    expect(details).toContain("App page: /dashboard/sandboxes");
    expect(details).not.toMatch(/internal-123|private/);
    expect(
      olderServerDiagnostic({ ...unavailable, version: "1.2.3" }),
    ).toContainEqual({ label: "Version", value: "1.2.3" });
  });

  it("withholds unsafe response text and strips sandbox identifiers from page paths", async () => {
    const { olderServerDetailsText } = await loadCopy("offStateCopy");
    const details = olderServerDetailsText({
      ...unavailable,
      message:
        "See https://example.org/debug?session=abc123 or use Bearer requestcredential.",
      page: "https://example.org/dashboard/sandboxes/opaque-id/files?session=abc123",
    });
    expect(details).not.toMatch(
      /example.org|abc123|requestcredential|opaque-id/,
    );
    expect(details).toContain("App page: /dashboard/sandboxes");
    expect(details).toContain("Server message: Not available to share");
  });

  it("states three distinct off conditions without a breakable phrasal verb", async () => {
    const { OFF_OLDER_SERVER_TITLE } = await loadCopy("offStateCopy");
    expect(OFF_TITLE).toBe("Sandboxes are off on this deployment");
    expect(OFF_REASON_TITLE).toBe(
      "Sandboxes are unavailable on this deployment",
    );
    expect(OFF_OLDER_SERVER_TITLE).toBe("Sandboxes service is unavailable");
    expect(OFF_LINE_MEMBER).toMatch(/your workspace admin/i);
    expect(OFF_LINE_MEMBER).not.toMatch(/this deployment|sandbox host/i);
  });
});

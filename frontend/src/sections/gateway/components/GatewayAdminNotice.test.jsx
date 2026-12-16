import React from "react";
import { afterEach, describe, it, expect, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";

import GatewayAdminNotice from "./GatewayAdminNotice";
import {
  GATEWAY_ADMIN_ASK,
  GATEWAY_ADMIN_NOTICE,
  GATEWAY_ADMIN_ONLY,
  gatewayAdminRequest,
  gatewayAdminWhere,
} from "../constants/gatewayAdmin";

let mockOrgLevel = null;
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: mockOrgLevel }),
}));

// The page-level reason a Member or a Viewer cannot change a gateway config
// page, as visible text with who to ask: the disabled controls' hover
// tooltip alone never shows on a touch screen or at a glance. Owners and
// Admins see nothing, and nor does anyone before their role has loaded, so
// an Admin never sees it flash.
describe("GatewayAdminNotice", () => {
  it("says who can make changes and who to ask", () => {
    expect(GATEWAY_ADMIN_NOTICE).toBe(
      "Only an Owner or Admin can make changes here. Ask an Owner or Admin of this organization.",
    );
    expect(GATEWAY_ADMIN_ONLY).toBe("Owner or Admin only");
  });

  // A card or a footer that locks one setting names it, says where an Owner
  // or Admin changes it, and keeps the same ask as the page notice.
  it("names the setting, the place an Owner or Admin changes it, and who to ask", () => {
    expect(GATEWAY_ADMIN_ASK).toBe(
      "Ask an Owner or Admin of this organization.",
    );
    expect(GATEWAY_ADMIN_NOTICE.endsWith(GATEWAY_ADMIN_ASK)).toBe(true);
    expect(
      gatewayAdminWhere("change auto routing", "here on the Auto routing page"),
    ).toBe(
      "Only an Owner or Admin can change auto routing, here on the Auto routing page. Ask an Owner or Admin of this organization.",
    );
  });

  it.each([
    ["a Member", 3],
    ["a Viewer", 1],
  ])("shows %s one line with the reason", (_who, level) => {
    mockOrgLevel = level;
    render(<GatewayAdminNotice />);
    const lines = screen.getAllByText(GATEWAY_ADMIN_NOTICE);
    expect(lines).toHaveLength(1);
    const [line] = lines;
    expect(line.tagName).toBe("P");
    expect(line.textContent).toBe(GATEWAY_ADMIN_NOTICE);
    const notice = screen.getByTestId("gateway-admin-notice");
    expect(notice).toContainElement(line);
    // Helper text, not a tooltip: the words are on the page, with no link.
    expect(notice).toBeVisible();
    expect(screen.queryByRole("tooltip")).toBeNull();
    expect(notice.querySelector("a")).toBeNull();
    // The icon is decoration, outside the sentence.
    const icon = notice.querySelector("[aria-hidden='true']");
    expect(icon).not.toBeNull();
    expect(line).not.toContainElement(icon);
  });

  it.each([
    ["an Owner", 15],
    ["an Admin", 8],
    ["a user whose level is null", null],
    ["a user whose level is undefined", undefined],
  ])("shows %s nothing", (_who, level) => {
    mockOrgLevel = level;
    const { container } = render(<GatewayAdminNotice />);
    expect(screen.queryByText(GATEWAY_ADMIN_NOTICE)).toBeNull();
    expect(screen.queryByTestId("gateway-admin-notice")).toBeNull();
    expect(container).toBeEmptyDOMElement();
  });

  // The notice's one real step for a Member: a ready-to-send request that
  // names the page and links to it, to paste into whatever the team uses.
  // No new notification system: the text goes to the clipboard, or, when
  // the clipboard is unavailable, shows on the page to select by hand.
  describe("request for an Owner or Admin", () => {
    const PAGE_URL = `${window.location.origin}${window.location.pathname}${window.location.search}`;
    const originalClipboard = navigator.clipboard;
    const originalTitle = document.title;

    const setClipboard = (value) =>
      Object.defineProperty(navigator, "clipboard", {
        value,
        configurable: true,
      });

    afterEach(() => {
      setClipboard(originalClipboard);
      document.title = originalTitle;
    });

    it("names the page and its address in plain words", () => {
      expect(
        gatewayAdminRequest("MCP", "https://app.example/gateway/mcp"),
      ).toBe(
        "Could you make a change for me on the AI Gateway MCP page? Only an Owner or Admin of our organization can change it there: https://app.example/gateway/mcp",
      );
      expect(gatewayAdminRequest("", "https://app.example/gateway/mcp")).toBe(
        "Could you make a change for me on this AI Gateway page? Only an Owner or Admin of our organization can change it there: https://app.example/gateway/mcp",
      );
    });

    it("copies the request for a Member and says it was copied", async () => {
      mockOrgLevel = 3;
      document.title = "MCP";
      const writeText = vi.fn(() => Promise.resolve());
      setClipboard({ writeText });
      render(<GatewayAdminNotice />);
      // The reason line stays exactly as it was.
      expect(screen.getByText(GATEWAY_ADMIN_NOTICE).tagName).toBe("P");
      const button = screen.getByRole("button", {
        name: "Copy request for an Owner or Admin",
      });
      expect(screen.getByTestId("gateway-admin-notice")).toContainElement(
        button,
      );
      await act(async () => {
        fireEvent.click(button);
      });
      expect(writeText).toHaveBeenCalledWith(
        gatewayAdminRequest("MCP", PAGE_URL),
      );
      expect(button).toHaveTextContent("Request copied");
      expect(screen.getByRole("status")).toHaveTextContent(
        "Request copied. Paste it to an Owner or Admin of this organization.",
      );
      expect(screen.queryByTestId("gateway-admin-request-text")).toBeNull();
    });

    it.each([
      ["is missing", undefined],
      [
        "refuses",
        { writeText: vi.fn(() => Promise.reject(new Error("denied"))) },
      ],
    ])(
      "shows the request to select when the clipboard %s",
      async (_how, clip) => {
        mockOrgLevel = 3;
        document.title = "Settings";
        setClipboard(clip);
        render(<GatewayAdminNotice />);
        await act(async () => {
          fireEvent.click(
            screen.getByRole("button", {
              name: "Copy request for an Owner or Admin",
            }),
          );
        });
        const text = screen.getByTestId("gateway-admin-request-text");
        expect(text).toBeVisible();
        expect(text).toHaveValue(gatewayAdminRequest("Settings", PAGE_URL));
        expect(text).toHaveAttribute("readonly");
        expect(text).toHaveAccessibleName(
          "Request for an Owner or Admin (copy it by hand)",
        );
        expect(screen.queryByText("Request copied")).toBeNull();
      },
    );

    it("offers no request to an Owner or an Admin", () => {
      mockOrgLevel = 8;
      render(<GatewayAdminNotice />);
      expect(screen.queryByRole("button")).toBeNull();
    });
  });
});

// After a refused write (the role changed under the page, or the page let the
// control through), the notice shows the server's refusal: cause then next
// step, as plain text. With no refusal it keeps today's line.
describe("GatewayAdminNotice after a refused write", () => {
  const envelope = {
    type: "refusal",
    kind: "auth",
    code: "GATEWAY_ADMIN_ONLY",
    cause:
      "Only Owners and Admins of this organization can change gateway settings.",
    next: "Ask an Owner or Admin of this organization to make the change.",
  };
  const refused = (error) => ({
    response: {
      status: 403,
      data: {
        status: false,
        code: "permission_denied",
        message:
          "Only an organization Owner or Admin can change the gateway's configuration.",
        error,
      },
    },
  });

  it.each([
    ["an Admin whose role changed", 8],
    ["a Member", 3],
    ["a user whose level is null", null],
  ])("shows %s the refusal's cause and next step", (_who, level) => {
    mockOrgLevel = level;
    render(<GatewayAdminNotice error={refused(envelope)} />);
    const notice = screen.getByTestId("gateway-admin-notice");
    const line = notice.querySelector("p");
    expect(line.textContent).toBe(`${envelope.cause} ${envelope.next}`);
    expect(notice.getAttribute("data-refusal-code")).toBe("GATEWAY_ADMIN_ONLY");
    expect(screen.queryByText(GATEWAY_ADMIN_NOTICE)).toBeNull();
  });

  it("renders the server's text as plain text, never markup", () => {
    mockOrgLevel = 3;
    const cause = "Only <b>Owners</b> can [change](https://example.test) this.";
    render(<GatewayAdminNotice error={refused({ ...envelope, cause })} />);
    const notice = screen.getByTestId("gateway-admin-notice");
    expect(notice.querySelector("b")).toBeNull();
    expect(notice.querySelector("a")).toBeNull();
    expect(notice.querySelector("p").textContent).toBe(
      `${cause} ${envelope.next}`,
    );
  });

  it("falls back to today's line for a 403 without the envelope", () => {
    mockOrgLevel = 3;
    render(
      <GatewayAdminNotice
        error={refused(
          "Only an organization Owner or Admin can change the gateway's configuration.",
        )}
      />,
    );
    expect(screen.getByText(GATEWAY_ADMIN_NOTICE)).toBeTruthy();
    expect(
      screen
        .getByTestId("gateway-admin-notice")
        .hasAttribute("data-refusal-code"),
    ).toBe(false);
  });
});

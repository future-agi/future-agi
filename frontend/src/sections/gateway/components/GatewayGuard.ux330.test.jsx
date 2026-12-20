import React from "react";
import { createTheme, getContrastRatio } from "@mui/material/styles";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import { palette } from "src/theme/palette";
import GatewayGuard from "./GatewayGuard";
import GatewayEmptyState from "./GatewayEmptyState";

const context = vi.hoisted(() => ({ value: {} }));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => context.value,
}));

const renderGuard = (options) =>
  render(
    <HelmetProvider>
      <GatewayGuard>
        <div>Gateway content</div>
      </GatewayGuard>
    </HelmetProvider>,
    options,
  );

beforeEach(() => {
  context.value = {
    gatewayId: null,
    isLoading: false,
    error: null,
    refreshGateways: vi.fn(),
  };
});

describe("GWUX-01 gateway unavailable presentation", () => {
  it("keeps the shared page frame and h1 when no gateway resolves", () => {
    renderGuard();
    const frame = screen.getByTestId("gateway-guard-empty");
    expect(
      within(frame).getByRole("heading", { level: 1, name: "AI Gateway" }),
    ).toBeInTheDocument();
    expect(
      frame.querySelector('[data-clearance="floating-button"]'),
    ).toBeInTheDocument();
    expect(screen.queryByText("Gateway content")).not.toBeInTheDocument();
  });

  it("gives hosted and self-hosted users neutral next steps after failure and keeps Retry", async () => {
    context.value.error = new Error("read failed");
    renderGuard();
    expect(
      screen.getByText(
        "We couldn't load the gateway page. Try again in a moment. If this continues, contact your administrator.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/gateway container/i)).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(context.value.refreshGateways).toHaveBeenCalledTimes(1);
  });

  it.each(["light", "dark"])(
    "shows only the fixed failure message with accessible danger text in %s mode",
    (mode) => {
      const theme = createTheme({ palette: palette(mode) });
      context.value.error = Object.assign(
        new Error("Unable to load gateways"),
        {
          stack: "PRIVATE_STACK_TRACE",
          response: { data: "RAW_RESPONSE_BODY" },
        },
      );
      renderGuard({ theme });
      const detail = screen.getByText("The gateway request failed.");
      expect(detail).toHaveStyle({ color: theme.palette.status.danger.fg });
      expect(
        getContrastRatio(
          window.getComputedStyle(detail).color,
          theme.palette.background.paper,
        ),
      ).toBeGreaterThanOrEqual(4.5);
      expect(
        screen.queryByText(
          /Unable to load gateways|PRIVATE_STACK_TRACE|RAW_RESPONSE_BODY/,
        ),
      ).not.toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Try again" }),
      ).toBeInTheDocument();
    },
  );

  describe.each(["guard", "empty state"])(
    "%s error-message hardening",
    (subject) => {
      it.each([
        ["object", { detail: "NOT_A_STRING" }],
        ["array", ["NOT_A_STRING"]],
        ["number", 12345],
        ["zero", 0],
        ["boolean", true],
        ["null", null],
        ["undefined", undefined],
        ["empty string", ""],
        ["whitespace", " \n\t "],
      ])(
        "never displays a %s message or breaks recovery",
        (_label, message) => {
          context.value.error = { message };
          if (subject === "guard") {
            renderGuard();
          } else {
            render(
              <GatewayEmptyState
                variant="no-gateway"
                errorMessage={message}
                onAction={context.value.refreshGateways}
              />,
            );
          }
          const description = screen.getByText(
            "We couldn't load the gateway page. Try again in a moment. If this continues, contact your administrator.",
          );
          if (subject === "guard") {
            expect(description.querySelector("span")).toHaveTextContent(
              "The gateway request failed.",
            );
          } else {
            expect(description.querySelector("span")).toBeNull();
            expect(description.textContent.trim()).toBe(
              "We couldn't load the gateway page. Try again in a moment. If this continues, contact your administrator.",
            );
          }
          expect(
            screen.queryByText(/NOT_A_STRING|12345/),
          ).not.toBeInTheDocument();
          expect(
            screen.getByRole("button", { name: "Try again" }),
          ).toBeEnabled();
        },
      );
    },
  );

  it.each([null, undefined])(
    "omits failure detail when error is %s",
    (error) => {
      context.value.error = error;
      renderGuard();
      expect(
        screen.queryByText("The gateway request failed."),
      ).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Try again" })).toBeEnabled();
    },
  );

  it("does not read the server-provided message", () => {
    context.value.error = {
      get message() {
        throw new Error("Server message must not be read");
      },
    };
    renderGuard();
    expect(screen.getByText("The gateway request failed.")).toBeInTheDocument();
  });

  it("treats a confirmed empty list as absence rather than failure", () => {
    renderGuard();
    expect(screen.getByText("No gateway available")).toBeInTheDocument();
    expect(
      screen.getByText(/No gateway is available for this organization/),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/couldn't load|request failed/i),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /create|add gateway/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: /create|add gateway/i }),
    ).not.toBeInTheDocument();
  });

  it("disables Retry and announces query refresh activity", () => {
    context.value.isRefreshing = true;
    renderGuard();
    expect(
      screen.getByRole("button", { name: "Trying again..." }),
    ).toBeDisabled();
    expect(screen.getByRole("status")).toHaveTextContent(
      "Checking for an available gateway...",
    );
    fireEvent.click(screen.getByRole("button", { name: "Trying again..." }));
    expect(context.value.refreshGateways).not.toHaveBeenCalled();
  });

  it("keeps Retry single-flight until its promise settles even before query flags update", async () => {
    let finish;
    context.value.error = new Error("read failed");
    context.value.refreshGateways = vi.fn(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    renderGuard();
    await userEvent.dblClick(screen.getByRole("button", { name: "Try again" }));
    expect(context.value.refreshGateways).toHaveBeenCalledTimes(1);
    expect(
      screen.getByRole("button", { name: "Trying again..." }),
    ).toBeDisabled();
    expect(screen.getByRole("status")).toHaveTextContent(
      "Checking for an available gateway...",
    );
    await act(async () => {
      finish();
    });
    expect(screen.getByRole("button", { name: "Try again" })).toBeEnabled();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("allows another explicit attempt after a rejected refresh promise", async () => {
    context.value.error = new Error("read failed");
    context.value.refreshGateways = vi
      .fn()
      .mockRejectedValue(new Error("refresh failed"));
    renderGuard();
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Try again" })).toBeEnabled(),
    );
    expect(screen.getByText("The gateway request failed.")).toBeInTheDocument();
    expect(screen.queryByText("refresh failed")).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(context.value.refreshGateways).toHaveBeenCalledTimes(2);
  });

  it("does not hide a cached gateway after a background read failure", () => {
    context.value.gatewayId = "gateway-1";
    context.value.error = new Error("background read failed");
    context.value.isRefreshing = true;
    renderGuard();
    expect(screen.getByText("Gateway content")).toBeInTheDocument();
    expect(screen.queryByTestId("gateway-guard-empty")).not.toBeInTheDocument();
  });

  it("preserves loading and resolved gateway behaviour", () => {
    context.value.isLoading = true;
    const view = renderGuard();
    expect(screen.getByTestId("gateway-guard-loading")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Try again" }),
    ).not.toBeInTheDocument();
    context.value = {
      ...context.value,
      isLoading: false,
      gatewayId: "gateway-1",
    };
    view.rerender(
      <HelmetProvider>
        <GatewayGuard>
          <div>Gateway content</div>
        </GatewayGuard>
      </HelmetProvider>,
    );
    expect(screen.getByText("Gateway content")).toBeInTheDocument();
    expect(screen.queryByTestId("gateway-guard-empty")).not.toBeInTheDocument();
  });
});

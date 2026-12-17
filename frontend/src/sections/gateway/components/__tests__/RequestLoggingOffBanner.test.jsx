import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import RequestLoggingOffBanner from "../RequestLoggingOffBanner";

describe("RequestLoggingOffBanner", () => {
  it("renders nothing when logging is missing or enabled", () => {
    const { container, rerender } = render(
      <RequestLoggingOffBanner logging={null} />,
    );
    expect(container.firstChild).toBeNull();

    rerender(<RequestLoggingOffBanner logging={{ request_logging: true }} />);
    expect(container.firstChild).toBeNull();

    rerender(<RequestLoggingOffBanner logging={{}} />);
    expect(container.firstChild).toBeNull();
  });

  // The gateway's /-/config always reports a content mode ("full" when none
  // is set); with logging off nothing is stored, so the banner leaves it out.
  it("says new requests aren't stored and links Gateway settings when logging is off", () => {
    render(
      <RequestLoggingOffBanner
        logging={{ request_logging: false, content_mode: "full" }}
      />,
    );

    const banner = screen.getByTestId("request-logging-off-banner");
    expect(banner).toHaveTextContent(
      "Request logging is off, so new requests aren't stored. Check Gateway settings.",
    );
    expect(banner).not.toHaveTextContent("Mode");
    expect(banner).not.toHaveTextContent("full");

    const link = screen.getByRole("link", { name: "Gateway settings" });
    expect(link).toHaveAttribute("href", "/dashboard/gateway/settings");
  });

  it("renders when GET /agentcc/gateways/{id}/config/ reports gateway_log_storage_mode off", () => {
    const configResponse = {
      gateway_log_storage_mode: "off",
      logging: { request_logging: false, storage_mode: "off" },
    };
    render(
      <RequestLoggingOffBanner
        logging={configResponse.logging}
        storageMode={configResponse.gateway_log_storage_mode}
      />,
    );

    const banner = screen.getByTestId("request-logging-off-banner");
    expect(banner).toHaveTextContent(
      "Request logging is off, so new requests aren't stored. Check Gateway settings.",
    );
  });

  it("renders when only storageMode prop is off and hides when raw_050", () => {
    const { container, rerender } = render(
      <RequestLoggingOffBanner storageMode="off" />,
    );
    expect(screen.getByTestId("request-logging-off-banner")).toBeInTheDocument();

    rerender(
      <RequestLoggingOffBanner
        logging={{ request_logging: true, storage_mode: "raw_050" }}
        storageMode="raw_050"
      />,
    );
    expect(container.firstChild).toBeNull();
  });
});

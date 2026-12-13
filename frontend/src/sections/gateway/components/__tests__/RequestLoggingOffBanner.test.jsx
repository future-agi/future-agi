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

  it("shows off notice, content mode, and Gateway settings link when logging is disabled", () => {
    render(
      <RequestLoggingOffBanner
        logging={{ request_logging: false, content_mode: "metadata_only" }}
      />,
    );

    const banner = screen.getByTestId("request-logging-off-banner");
    expect(banner).toHaveTextContent(
      "Request logging is off: requests are not stored.",
    );
    expect(banner).toHaveTextContent("Mode: metadata_only.");

    const link = screen.getByRole("link", { name: "Gateway settings" });
    expect(link).toHaveAttribute("href", "/dashboard/gateway/settings");
  });

  it("omits mode text when content_mode is not reported", () => {
    render(<RequestLoggingOffBanner logging={{ request_logging: false }} />);

    const banner = screen.getByTestId("request-logging-off-banner");
    expect(banner).toHaveTextContent(
      "Request logging is off: requests are not stored.",
    );
    expect(banner).not.toHaveTextContent("Mode:");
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
      "Request logging is off: requests are not stored.",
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

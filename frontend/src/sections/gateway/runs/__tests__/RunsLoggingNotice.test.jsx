import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import RunsLoggingNotice from "../RunsLoggingNotice";

const { config } = vi.hoisted(() => ({ config: { data: undefined } }));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1" }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => config,
}));

describe("Runs with log storage off", () => {
  it("says that new requests are not stored", () => {
    config.data = { gateway_log_storage_mode: "off" };
    render(<RunsLoggingNotice />);
    expect(screen.getByText(/Request logging is off/)).toBeInTheDocument();
  });

  it.each([undefined, { gateway_log_storage_mode: "raw_050" }])(
    "says nothing for %j",
    (data) => {
      config.data = data;
      render(<RunsLoggingNotice />);
      expect(screen.queryByText(/Request logging is off/)).toBeNull();
    },
  );
});

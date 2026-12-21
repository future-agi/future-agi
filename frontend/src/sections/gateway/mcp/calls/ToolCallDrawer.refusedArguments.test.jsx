import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { renderMcp, demoToolCall } from "../testing/renderMcp";
import ToolCallDrawer from "./ToolCallDrawer";

// A call refused before its tool was called keeps no arguments, in any
// content mode: its drawer says they were withheld because the call was
// refused. A keyed HMAC-SHA256 fingerprint is shown only when the marker
// carries one (commit 19fbe7fe, refused calls withhold their arguments, kept
// an unkeyed sha256 that is no longer shown). An allowed call is unchanged.

const { status, api } = vi.hoisted(() => ({
  status: { current: {} },
  api: { get: null },
}));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => status.current,
}));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  const { vi: v } = await import("vitest");
  api.get = v.fn();
  return { ...actual, default: { ...actual.default, get: api.get } };
});

const HMAC = "0b5c1f8e2a7d4c9366e1a0f4b8d2c7e5a9f3d6b1c4e8a2f7d0b3c6e9a1f4d7b2";
const LEGACY =
  "86175fd0e72276b1d0f5535f08d71b107ede289e8a5d64a04f37ad59f87bebd2";
const WITHHELD = "The arguments were withheld because the call was refused.";
const KEYED =
  "The arguments were withheld because the call was refused. Only their keyed fingerprint (HMAC-SHA256) is kept.";

function serve(detail) {
  api.get.mockImplementation(async (url) => {
    if (url.startsWith("/agentcc/mcp/tool-calls/"))
      return { data: { result: detail } };
    throw new Error(`unexpected GET ${url}`);
  });
}

beforeEach(() => {
  status.current = {
    data: { enabled: true, features: { tool_call_explorer: true } },
  };
});

const REFUSED = {
  outcome: "denied",
  is_error: true,
  error_class: "denied",
  error_origin: "gateway",
  error_code: "tool_denied",
  denied_by: "policy",
  dispatched: false,
  approval_id: "",
};

function mount(overrides) {
  renderMcp(
    <ToolCallDrawer
      gatewayId="gw-1"
      call={demoToolCall(overrides)}
      onClose={() => {}}
    />,
  );
}

describe("a refused tool call's arguments", () => {
  for (const mode of ["full", "metadata", "none"]) {
    it(`are withheld with no fingerprint when the marker has no digest under content mode ${mode}`, async () => {
      serve({
        ...demoToolCall({ ...REFUSED, content_mode: mode }),
        arguments: { withheld: "refused" },
      });
      mount({ ...REFUSED, content_mode: mode });
      expect(await screen.findByText(WITHHELD)).toBeInTheDocument();
      expect(screen.queryByLabelText(/fingerprint/i)).toBeNull();
      expect(screen.queryByText(/fingerprint/i)).toBeNull();
      expect(screen.queryByText(/"withheld"/)).toBeNull();
      expect(
        screen.queryByText(
          "Arguments and result are not stored for this call.",
        ),
      ).toBeNull();
    });
  }

  it("shows the keyed fingerprint when the marker carries hmac_sha256", async () => {
    serve({
      ...demoToolCall({ ...REFUSED, content_mode: "full" }),
      arguments: { withheld: "refused", hmac_sha256: HMAC },
    });
    mount({ ...REFUSED, content_mode: "full" });
    expect(await screen.findByText(KEYED)).toBeInTheDocument();
    expect(
      screen.getByLabelText("Arguments keyed fingerprint (HMAC-SHA256)"),
    ).toHaveTextContent(HMAC);
  });

  it("ignores a legacy unkeyed sha256 and never renders it", async () => {
    serve({
      ...demoToolCall({ ...REFUSED, content_mode: "full" }),
      arguments: { withheld: "refused", sha256: LEGACY },
    });
    mount({ ...REFUSED, content_mode: "full" });
    expect(await screen.findByText(WITHHELD)).toBeInTheDocument();
    expect(screen.queryByText(new RegExp(LEGACY))).toBeNull();
    expect(screen.queryByText(/fingerprint/i)).toBeNull();
    expect(document.body.textContent).not.toContain(LEGACY);
  });

  it("ignores a malformed hmac_sha256", async () => {
    serve({
      ...demoToolCall({ ...REFUSED, content_mode: "full" }),
      arguments: {
        withheld: "refused",
        hmac_sha256: "NOT-HEX",
        sha256: LEGACY,
      },
    });
    mount({ ...REFUSED, content_mode: "full" });
    expect(await screen.findByText(WITHHELD)).toBeInTheDocument();
    expect(document.body.textContent).not.toContain("NOT-HEX");
    expect(document.body.textContent).not.toContain(LEGACY);
  });

  it("shows an allowed call's arguments as before", async () => {
    serve({
      ...demoToolCall({ outcome: "success", content_mode: "full" }),
      arguments: { query: "synthetic allowed argument" },
    });
    mount({ outcome: "success", content_mode: "full", dispatched: true });
    expect(
      await screen.findByText(/synthetic allowed argument/),
    ).toBeInTheDocument();
    expect(screen.queryByText(WITHHELD)).toBeNull();
  });
});

import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { renderMcp, demoToolCall } from "../testing/renderMcp";
import ToolCallDrawer from "./ToolCallDrawer";

// A6: the call drawer says what a value means in words. Stored codes (the
// caller kind, the credential source, the protocol version and the content
// mode) are never shown as content.
const { status } = vi.hoisted(() => ({ status: { current: {} } }));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => status.current,
}));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));

beforeEach(() => {
  status.current = {
    data: { enabled: true, features: { tool_call_explorer: true } },
  };
});

function mount(overrides) {
  renderMcp(
    <ToolCallDrawer
      gatewayId="gw-1"
      call={demoToolCall(overrides)}
      onClose={() => {}}
    />,
  );
}

function row(label) {
  const term = [...document.querySelectorAll("dt")].find(
    (dt) => dt.textContent === label,
  );
  return term ? term.nextElementSibling.textContent : null;
}

describe("tool-call drawer values in words (A6)", () => {
  it("does not show the key caller as a raw caller kind", () => {
    mount({ principal_kind: "key" });
    expect(row("Key")).toBe("Unnamed key");
    expect(row("Caller")).toBe("API key");
    expect(screen.queryByText("key")).toBeNull();
  });

  it("names other callers in words", () => {
    mount({ principal_kind: "oauth", api_key_id: "" });
    expect(row("Caller")).toBe("OAuth sign-in");
    expect(screen.queryByText("oauth")).toBeNull();
  });

  it("names the credential in words", () => {
    mount({ credential_source: "vault" });
    expect(row("Credential")).toBe("Stored credential");
    expect(screen.queryByText("vault")).toBeNull();
  });

  it("hides a credential code it has no words for", () => {
    mount({ credential_source: "x_unknown" });
    expect(row("Credential")).toBeNull();
    expect(screen.queryByText("x_unknown")).toBeNull();
  });

  it("keeps the protocol version out of the content", () => {
    mount({ protocol_version: "2025-06-18" });
    expect(row("Protocol")).toBeNull();
    expect(screen.queryByText(/2025-06-18/)).toBeNull();
  });

  it("says the content is not stored without the content mode code", () => {
    mount({ content_mode: "metadata" });
    expect(
      screen.getByText("Arguments and result are not stored for this call."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/content mode/i)).toBeNull();
    expect(screen.queryByText(/metadata/)).toBeNull();
  });

  it("keeps the protocol version and content mode codes behind Copy reference", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    mount({ protocol_version: "2025-06-18", content_mode: "metadata" });
    fireEvent.click(screen.getByRole("button", { name: "Copy reference" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
    const copied = writeText.mock.calls[0][0];
    expect(copied).toContain("Protocol: 2025-06-18");
    expect(copied).toContain("Content mode: metadata");
  });
});

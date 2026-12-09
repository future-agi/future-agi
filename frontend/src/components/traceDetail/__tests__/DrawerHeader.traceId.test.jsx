import React from "react";
import { render, screen } from "src/utils/test-utils";
import { describe, expect, it, vi } from "vitest";
import DrawerHeader from "../DrawerHeader";
import { cssAtWidth } from "./phoneWidth.helpers";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const TRACE_ID = "12345678-1234-4321-8765-1234abcdef90";
const DESKTOP_WIDTH = 1440;

function renderTraceId() {
  render(<DrawerHeader traceId={TRACE_ID} onClose={vi.fn()} />);
  return screen.getByTitle(TRACE_ID);
}

describe("desktop trace drawer ID", () => {
  it("labels the identifier Trace ID:", () => {
    renderTraceId();
    expect(screen.getByText("Trace ID:", { exact: true })).toBeVisible();
  });

  it("lets the Trace ID group use the available space", () => {
    const id = renderTraceId();
    const group = id.parentElement;

    expect(["", "none"]).toContain(
      cssAtWidth(group, "max-width", DESKTOP_WIDTH),
    );
    expect(id.textContent).toBe(TRACE_ID);
  });

  it("ellipsizes only the head and keeps the suffix when space is limited", () => {
    const id = renderTraceId();
    const head = screen.getByTestId("trace-id-head");
    const tail = screen.getByTestId("trace-id-tail");

    expect(cssAtWidth(id, "display", DESKTOP_WIDTH)).toBe("flex");
    expect(cssAtWidth(id, "min-width", DESKTOP_WIDTH)).toBe("0");
    expect(cssAtWidth(head, "text-overflow", DESKTOP_WIDTH)).toBe("ellipsis");
    expect(cssAtWidth(tail, "flex-shrink", DESKTOP_WIDTH)).toBe("0");
    expect(tail).toHaveTextContent(TRACE_ID.slice(-8));
  });
});

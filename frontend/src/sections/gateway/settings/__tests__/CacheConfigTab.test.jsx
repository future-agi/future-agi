import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import CacheConfigTab from "../CacheConfigTab";

// The gateway applies an organization's cache on/off, default TTL, and opt-in
// semantic cache toggle + similarity threshold. Stored backend, connection,
// size limits, and edge settings are never shown and never dropped.

const STORED = {
  enabled: true,
  default_ttl: "10m",
  max_entries: 20000,
  backend: "redis",
  redis: {
    address: "cache.internal:6379",
    mode: "single",
    password: "hunter2-not-for-screens",
    tls: true,
  },
  semantic: {
    enabled: true,
    threshold: 0.9,
    backend: "qdrant",
    qdrant: { url: "http://qdrant:6333", api_key: "qd-secret-value" },
  },
  edge: { enabled: true, default_ttl: 300, require_opt_in: true },
};

function renderTab(cache = STORED, props = {}) {
  const onChange = vi.fn();
  render(<CacheConfigTab cache={cache} onChange={onChange} {...props} />);
  return onChange;
}

describe("Org config > Cache", () => {
  it("edits on/off, default TTL, semantic toggle, and threshold while keeping every other stored key", async () => {
    const user = userEvent.setup();
    const onChange = renderTab();

    await user.click(
      screen.getByRole("checkbox", { name: "Enable response cache" }),
    );
    expect(onChange).toHaveBeenLastCalledWith({ ...STORED, enabled: false });

    const ttl = screen.getByRole("textbox", { name: "Default TTL" });
    await user.type(ttl, "s");
    expect(onChange).toHaveBeenLastCalledWith({
      ...STORED,
      default_ttl: "10ms",
    });

    await user.click(
      screen.getByRole("checkbox", { name: "Enable semantic cache" }),
    );
    expect(onChange).toHaveBeenLastCalledWith({
      ...STORED,
      semantic: { ...STORED.semantic, enabled: false },
    });

    const threshold = screen.getByRole("spinbutton", {
      name: "Similarity threshold",
    });
    fireEvent.change(threshold, { target: { value: "0.93" } });
    expect(onChange).toHaveBeenLastCalledWith({
      ...STORED,
      semantic: { ...STORED.semantic, threshold: 0.93 },
    });
  });

  it("defaults semantic cache OFF when omitted and sets a default threshold when opted in", async () => {
    const user = userEvent.setup();
    const onChange = renderTab({ enabled: true, default_ttl: "5m" });

    const semanticToggle = screen.getByRole("checkbox", {
      name: "Enable semantic cache",
    });
    expect(semanticToggle).not.toBeChecked();
    expect(
      screen.queryByRole("spinbutton", { name: "Similarity threshold" }),
    ).toBeNull();

    await user.click(semanticToggle);
    expect(onChange).toHaveBeenLastCalledWith({
      enabled: true,
      default_ttl: "5m",
      semantic: { enabled: true, threshold: 0.95 },
    });
  });

  it("offers no control and shows no secret or backend value the gateway does not read", () => {
    renderTab();
    expect(screen.getAllByRole("checkbox")).toHaveLength(2);
    expect(screen.getAllByRole("textbox")).toHaveLength(1);
    expect(screen.getAllByRole("spinbutton")).toHaveLength(1);
    const text = document.body.textContent;
    for (const stored of [
      "20,000",
      "cache.internal:6379",
      "hunter2-not-for-screens",
      "qd-secret-value",
      "http://qdrant:6333",
    ]) {
      expect(text).not.toContain(stored);
    }
  });

  it("disables all controls when the gateway does not run response caching", () => {
    renderTab(STORED, { disabled: true });
    expect(
      screen.getByRole("checkbox", { name: "Enable response cache" }),
    ).toBeDisabled();
    expect(screen.getByRole("textbox", { name: "Default TTL" })).toBeDisabled();
    expect(
      screen.getByRole("checkbox", { name: "Enable semantic cache" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("spinbutton", { name: "Similarity threshold" }),
    ).toBeDisabled();
  });

  it("shows the TTL and semantic controls only while the cache is on", () => {
    renderTab({ enabled: false, default_ttl: "5m" });
    expect(screen.queryByRole("textbox", { name: "Default TTL" })).toBeNull();
    expect(
      screen.queryByRole("checkbox", { name: "Enable semantic cache" }),
    ).toBeNull();
    expect(
      screen.queryByRole("spinbutton", { name: "Similarity threshold" }),
    ).toBeNull();
  });

  it("rejects out-of-range thresholds (0.25, 1.01, empty) and accepts 0.50, 0.85, and 1.00", () => {
    const onChange = renderTab();
    const threshold = screen.getByRole("spinbutton", {
      name: "Similarity threshold",
    });

    for (const invalid of ["0.25", "1.01", ""]) {
      onChange.mockClear();
      fireEvent.change(threshold, { target: { value: invalid } });
      expect(onChange).not.toHaveBeenCalled();
      expect(threshold).toHaveAttribute("aria-invalid", "true");
      expect(
        screen.getByText("Enter a threshold between 0.50 and 1.00"),
      ).toBeInTheDocument();
    }

    for (const [raw, numeric] of [
      ["0.50", 0.5],
      ["0.85", 0.85],
      ["1.00", 1],
    ]) {
      onChange.mockClear();
      fireEvent.change(threshold, { target: { value: raw } });
      expect(onChange).toHaveBeenCalledWith({
        ...STORED,
        semantic: { ...STORED.semantic, threshold: numeric },
      });
      expect(threshold).toHaveAttribute("aria-invalid", "false");
    }
  });

  it("flags an out-of-range stored threshold as invalid and resets it when re-enabled", async () => {
    const user = userEvent.setup();
    renderTab({
      ...STORED,
      semantic: { ...STORED.semantic, enabled: true, threshold: 0.25 },
    });
    const threshold = screen.getByRole("spinbutton", {
      name: "Similarity threshold",
    });
    expect(threshold).toHaveAttribute("aria-invalid", "true");
    expect(
      screen.getByText("Enter a threshold between 0.50 and 1.00"),
    ).toBeInTheDocument();

    const onChangeDisabled = renderTab({
      enabled: true,
      default_ttl: "5m",
      semantic: { enabled: false, threshold: 0.25 },
    });
    const toggles = screen.getAllByRole("checkbox", {
      name: "Enable semantic cache",
    });
    await user.click(toggles[1]);
    expect(onChangeDisabled).toHaveBeenLastCalledWith({
      enabled: true,
      default_ttl: "5m",
      semantic: { enabled: true, threshold: 0.95 },
    });
  });
});

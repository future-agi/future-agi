import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import CacheConfigTab from "../CacheConfigTab";

// The gateway applies an organization's cache on/off, default TTL, and whether the same
// words written another way match. It reads no threshold. A stored threshold, backend,
// connection, size limits, and edge settings are never shown and never dropped.

const SAME_WORDS = "Match the same words written another way";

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
  it("edits on/off, default TTL, and the same words while keeping every other stored key", async () => {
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

    await user.click(screen.getByRole("checkbox", { name: SAME_WORDS }));
    expect(onChange).toHaveBeenLastCalledWith({
      ...STORED,
      semantic: { ...STORED.semantic, enabled: false },
    });
  });

  it("is off when nothing is stored, and turning it on stores no threshold", async () => {
    const user = userEvent.setup();
    const onChange = renderTab({ enabled: true, default_ttl: "5m" });
    const toggle = screen.getByRole("checkbox", { name: SAME_WORDS });
    expect(toggle).not.toBeChecked();
    await user.click(toggle);
    expect(onChange).toHaveBeenLastCalledWith({
      enabled: true,
      default_ttl: "5m",
      semantic: { enabled: true },
    });
  });

  it("says what matches, what does not, and what else it needs", () => {
    renderTab();
    const text = document.body.textContent;
    expect(text).toContain("the same words in the same order");
    expect(text).toContain("Other words with the same meaning do not match.");
    expect(text).toContain("turns on cache.semantic too");
    expect(text).not.toMatch(/similar|semantic cache|threshold|cosine/i);
  });

  it("offers no control and shows no secret or backend value the gateway does not read", () => {
    renderTab();
    expect(screen.getAllByRole("checkbox")).toHaveLength(2);
    expect(screen.getAllByRole("textbox")).toHaveLength(1);
    expect(screen.queryByRole("spinbutton")).toBeNull();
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
    expect(screen.getByRole("checkbox", { name: SAME_WORDS })).toBeDisabled();
  });

  it("shows the TTL and the same words only while the cache is on", () => {
    renderTab({ enabled: false, default_ttl: "5m" });
    expect(screen.queryByRole("textbox", { name: "Default TTL" })).toBeNull();
    expect(screen.queryByRole("checkbox", { name: SAME_WORDS })).toBeNull();
  });

  // The server refuses a threshold outside 0.5 to 1, and there is no field for it.
  it("sends back a stored threshold that the server takes, and no other one", async () => {
    const user = userEvent.setup();
    for (const [stored, sent] of [
      [0.5, 0.5],
      ["0.85", "0.85"],
      [1, 1],
      [null, null],
      [0.25, 0.95],
      [1.01, 0.95],
      ["", 0.95],
      ["high", 0.95],
      [true, 0.95],
    ]) {
      const onChange = vi.fn();
      const cache = {
        ...STORED,
        semantic: { enabled: true, threshold: stored },
      };
      const view = render(<CacheConfigTab cache={cache} onChange={onChange} />);
      await user.type(
        screen.getByRole("textbox", { name: "Default TTL" }),
        "s",
      );
      expect(onChange).toHaveBeenLastCalledWith({
        ...cache,
        default_ttl: "10ms",
        semantic: { enabled: true, threshold: sent },
      });
      view.unmount();
    }
  });
});

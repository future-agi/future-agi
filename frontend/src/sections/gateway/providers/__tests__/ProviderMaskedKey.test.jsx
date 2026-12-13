import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import ProviderDetailDrawer from "../ProviderDetailDrawer";
import { maskedKey } from "../maskedKey";

const row = (config) => ({
  id: "openai",
  name: "openai",
  displayName: "OpenAI",
  baseUrl: "https://llm.example.com",
  apiFormat: "openai",
  models: [],
  status: "healthy",
  statusReason: "",
  requests: null,
  avgLatencyMs: null,
  errorRate: null,
  config,
});

const HINT = {
  fragment: "sk-proj-…a1b2",
  added_by_role: "Admin",
  added_at: "2026-11-29T10:15:00+00:00",
};

const renderDrawer = (canWrite) =>
  render(
    <ProviderDetailDrawer
      row={row({ id: "c1", key_hint: HINT })}
      onClose={vi.fn()}
      canWrite={canWrite}
      onEdit={vi.fn()}
      onRemove={vi.fn()}
      orgProviders={[]}
    />,
  );

describe("maskedKey", () => {
  it("masks to four bullets and the last four characters", () => {
    expect(maskedKey({ fragment: "sk-proj-…a1b2" })).toBe("••••a1b2");
    expect(maskedKey({ fragment: "…a1b2" })).toBe("••••a1b2");
  });
  it("keeps the saved key's last four exactly, punctuation included", () => {
    expect(maskedKey({ fragment: "sk-ant-…9_-x" })).toBe("••••9_-x");
    expect(maskedKey({ fragment: "…ab-_" })).toBe("••••ab-_");
  });
  it("is null without a fragment", () => {
    expect(maskedKey(null)).toBeNull();
    expect(maskedKey(undefined)).toBeNull();
    expect(maskedKey({ fragment: null })).toBeNull();
    expect(maskedKey({ fragment: "" })).toBeNull();
  });
});

describe("Provider drawer: masked saved key", () => {
  it("shows only bullets and the last four to an Owner or Admin", () => {
    renderDrawer(true);
    expect(screen.getByText("••••a1b2")).toBeInTheDocument();
    expect(screen.queryByText(/sk-proj-/)).toBeNull();
  });
  it("shows nothing of it to a Member or Viewer", () => {
    renderDrawer(false);
    expect(screen.queryByText(/a1b2/)).toBeNull();
    expect(screen.queryByText(/sk-proj-/)).toBeNull();
  });
});

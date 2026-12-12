import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import ProviderDetailDrawer from "../ProviderDetailDrawer";

// A provider row as the Providers list builds it from the gateway config
// read. `key_hint` is in that read for an Owner or Admin only; for anyone
// else the field is absent.
const row = (keyHint) => ({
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
  config: keyHint === undefined ? {} : { key_hint: keyHint },
});

const renderDrawer = (keyHint, canWrite = true) =>
  render(
    <ProviderDetailDrawer
      row={row(keyHint)}
      onClose={vi.fn()}
      canWrite={canWrite}
      onEdit={vi.fn()}
      onRemove={vi.fn()}
      orgProviders={[]}
    />,
  );

const HINT = {
  fragment: "sk-proj-…a1b2",
  added_by_role: "Admin",
  added_at: "2026-11-29T10:15:00+00:00",
};

describe("Provider drawer: saved key hint", () => {
  // The saved key shows masked (four bullets and the last four characters),
  // never the vendor prefix. Superseded by product commit c2c54c229a (the
  // masked format), its tail rule by the commit that follows 334934d5e3.
  it("shows the masked last four, and who added it and when, to an Owner or Admin", () => {
    renderDrawer(HINT);
    expect(screen.getByText("••••a1b2")).toBeInTheDocument();
    expect(screen.queryByText(/sk-proj-/)).toBeNull();
    expect(screen.getByText(/Added by Admin at /)).toBeInTheDocument();
    expect(screen.getByText(/Added by Admin at .*2026/)).toBeInTheDocument();
    expect(
      screen.getByText("Stored encrypted. Never shown again."),
    ).toBeInTheDocument();
  });

  it("shows no fragment for a short or custom key, only who added it and when", () => {
    renderDrawer({ ...HINT, fragment: null, added_by_role: "Owner" });
    expect(screen.queryByText(/…/)).toBeNull();
    expect(screen.getByText(/Added by Owner at /)).toBeInTheDocument();
  });

  it("shows only the time for a key saved before hints existed", () => {
    renderDrawer({
      fragment: null,
      added_by_role: null,
      added_at: HINT.added_at,
    });
    expect(screen.queryByText(/…/)).toBeNull();
    expect(
      screen.getByText(/Added by an Owner or Admin at /),
    ).toBeInTheDocument();
  });

  it("shows nothing about the hint to a Member or Viewer, even if the read had it", () => {
    renderDrawer(HINT, false);
    expect(screen.queryByText("sk-proj-…a1b2")).toBeNull();
    expect(screen.queryByText(/a1b2/)).toBeNull();
    expect(screen.queryByText(/Added by/)).toBeNull();
    expect(
      screen.getByText("Stored encrypted. Never shown again."),
    ).toBeInTheDocument();
  });

  it("shows nothing when the read has no hint field", () => {
    renderDrawer(undefined);
    expect(screen.queryByText(/Added by/)).toBeNull();
  });
});

import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import AdmissionBindingsEditor from "./AdmissionBindingsEditor";

const KEYS = {
  status: "ready",
  keys: [
    { id: "key-uuid-1", name: "Primary", status: "active" },
    { id: "key-uuid-2", name: "Batch", status: "active" },
  ],
};
const REPORT = {
  required: true,
  loading: false,
  listUnavailable: false,
  unbound: [{ id: "key-uuid-2", name: "Batch" }],
  uncapped: [{ key: "key-uuid-1", agent: "worker" }],
  unknownKeys: ["ghost-uuid-a", "ghost-uuid-b"],
  rolloutConflicts: [],
  needsAck: true,
  signature: "sig",
};
const DRAFT = {
  agents: [{ id: "worker", limit: "5" }],
  key_ids: [],
  bindings: [],
  ack: "",
};

function renderEditor() {
  return render(
    <AdmissionBindingsEditor
      draft={DRAFT}
      onChange={vi.fn()}
      report={REPORT}
      keys={KEYS}
      onReloadKeys={vi.fn()}
    />,
  );
}

describe("bindings editor keeps raw ids off the screen (R5, A6)", () => {
  it("unbound keys read by name with Bind key and Copy reference", () => {
    renderEditor();
    const list = screen.getByTestId("admission-unbound-keys");
    expect(list.textContent).not.toMatch(/key-uuid/);
    expect(within(list).getByText("Batch")).toBeInTheDocument();
    expect(
      within(list).getByRole("button", { name: "Bind Batch" }),
    ).toHaveTextContent("Bind key");
    expect(
      within(list).getByRole("button", { name: /copy reference/i }),
    ).toBeInTheDocument();
  });

  it("warnings and the acknowledgement use names and counts, not ids", () => {
    renderEditor();
    const warnings = screen.getByTestId("admission-warnings");
    expect(warnings.textContent).not.toMatch(/uuid/);
    expect(warnings.textContent).toMatch(
      /2 bound keys are not active keys of this organization/,
    );
    expect(
      within(warnings).getAllByRole("button", { name: /copy reference/i }),
    ).toHaveLength(2);
    expect(screen.getByTestId("admission-unbound-ack").textContent).not.toMatch(
      /uuid/,
    );
  });
});

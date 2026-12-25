import React from "react";
import { screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { renderSandboxes } from "../../sandboxes/__tests__/helpers";
import { workspace } from "../../sandboxes/__tests__/session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));

const { default: CodePanel } = await import("../CodePanel");

const request = (idempotent, path) => ({
  id: "make",
  label: "Make one",
  method: "POST",
  path,
  json: { name: "a" },
  idempotent,
});
const keyIn = (one) => {
  const { unmount } = renderSandboxes(<CodePanel requests={[one]} />);
  const line = screen
    .getByTestId("code-panel")
    .textContent.match(/-H (['"])Idempotency-Key: .+?\1/)[0];
  unmount();
  return line;
};

describe("The key in the code of a page", () => {
  it("is new at every run where each run makes another sandbox", () => {
    expect(keyIn(request("sandbox", "/workspace/sandboxes"))).toBe(
      `-H "Idempotency-Key: $(od -An -N16 -tx1 /dev/urandom | tr -d ' \\n')"`,
    );
  });

  it("stays the same for a deployment, which two runs must not make twice", () => {
    expect(keyIn(request("deploy", "/workspace/project-deployments"))).toMatch(
      /^-H 'Idempotency-Key: [A-Za-z0-9-]+'$/,
    );
  });
});

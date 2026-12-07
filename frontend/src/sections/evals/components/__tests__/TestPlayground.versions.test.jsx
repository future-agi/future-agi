/* eslint-disable react/prop-types */
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import TestPlayground from "../TestPlayground";

// Two saved versions: V2 is the default, V1 is older.
const versions = [
  { id: "version-2", version_number: 2, is_default: true },
  { id: "version-1", version_number: 1, is_default: false },
];

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("../../hooks/useEvalVersions", () => ({
  useEvalVersions: () => ({ data: { versions } }),
  useSetDefaultVersion: () => ({ mutateAsync: vi.fn() }),
}));
vi.mock("../../hooks/useCompositeEval", () => ({
  useExecuteCompositeEval: () => ({}),
  useExecuteCompositeEvalAdhoc: () => ({}),
}));
vi.mock("../../hooks/useErrorLocalizerPoll", () => ({
  default: () => ({ state: {}, start: vi.fn() }),
}));
vi.mock("src/hooks/use-credit-exhaustion", () => ({
  useCreditExhaustion: () => ({ handleError: vi.fn() }),
}));
vi.mock("../CodeEditor", () => ({ default: () => null }));
vi.mock("../EvalResultDisplay", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../DatasetTestMode", async () => ({
  default: (await import("react")).forwardRef(function DatasetPreview() {
    return null;
  }),
}));
vi.mock("../TracingTestMode", async () => ({
  default: (await import("react")).forwardRef(function TracingPreview() {
    return null;
  }),
}));
vi.mock("../SimulationTestMode", async () => ({
  default: (await import("react")).forwardRef(function SimulationPreview() {
    return null;
  }),
}));

async function openOlderVersionMenu({ isComposite }) {
  const user = userEvent.setup();
  render(
    <TestPlayground
      templateId="template-1"
      evalType="llm"
      isComposite={isComposite}
    />,
  );
  await user.click(screen.getByText("Versions"));
  const actions = screen.getAllByRole("button", { name: "Actions" });
  expect(actions).toHaveLength(versions.length);
  // The second row is V1, the older, non-default version.
  await user.click(actions[1]);
  return screen.getByRole("menu");
}

describe("Version menu", () => {
  it("offers Set as Default and Restore Version on a single evaluator's older version", async () => {
    const menu = await openOlderVersionMenu({ isComposite: false });

    expect(
      within(menu).getByRole("menuitem", { name: "Set as Default" }),
    ).toBeInTheDocument();
    expect(
      within(menu).getByRole("menuitem", { name: "Restore Version" }),
    ).toBeInTheDocument();
  });

  it("does not offer Set as Default on a composite's older version, and keeps Restore Version", async () => {
    const menu = await openOlderVersionMenu({ isComposite: true });

    expect(
      within(menu).queryByRole("menuitem", { name: "Set as Default" }),
    ).not.toBeInTheDocument();
    expect(
      within(menu).getByRole("menuitem", { name: "Restore Version" }),
    ).toBeInTheDocument();
  });
});

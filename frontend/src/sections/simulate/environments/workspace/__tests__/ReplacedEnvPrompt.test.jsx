import { describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";
import ReplacedEnvPrompt from "../ReplacedEnvPrompt";

const jobs = {
  "env-stopped": { name: "Billing voice agent", buildStatus: "failed" },
  "env-ready": { name: "Support agent", buildStatus: "ready" },
};

vi.mock("src/api/simulate-environments/environment", () => ({
  useHarnessJob: (id, { enabled }) =>
    enabled && jobs[id]
      ? { data: { id }, isSuccess: true, isError: false }
      : { data: undefined, isSuccess: false, isError: false },
  harnessJobToEnvironment: ({ id }) => ({ env: jobs[id] }),
}));

vi.mock("src/api/simulate-environments/environments", () => ({
  useDeleteEnvironment: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../../hooks/useDeleteRefusal", () => ({
  default: () => ({ showDeleteRefusal: vi.fn(), unlockConfirm: null }),
}));

describe("ReplacedEnvPrompt", () => {
  it("names the stopped environment it offers to delete", () => {
    render(
      <ReplacedEnvPrompt
        replacedId="env-stopped"
        currentId="env-new"
        onDone={vi.fn()}
      />,
    );

    expect(screen.getByText("Billing voice agent")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Delete" })).toBeInTheDocument();
  });

  it.each([
    ["this page's own environment", "env-new"],
    ["one that isn't stopped", "env-ready"],
  ])("offers nothing for %s, and clears the param", async (_, replacedId) => {
    const onDone = vi.fn();
    render(
      <ReplacedEnvPrompt
        replacedId={replacedId}
        currentId="env-new"
        onDone={onDone}
      />,
    );

    await waitFor(() => expect(onDone).toHaveBeenCalled());
    expect(screen.queryByRole("button", { name: "Delete" })).toBeNull();
  });
});

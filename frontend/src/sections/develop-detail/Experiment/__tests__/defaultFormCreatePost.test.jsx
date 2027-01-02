// A person who opens the default new-experiment drawer and clicks Run sends
// exactly one create POST, and its body holds only what the server declares:
// no error_policy, metadata or limits that were never chosen.
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ui, mountDrawer } from "./createAdmissionDrawer.fixture";

const api = vi.hoisted(() => ({ post: vi.fn(), get: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: api,
  endpoints: {
    develop: { experiment: { create: () => "/model-hub/experiments/v2/" } },
  },
}));
beforeEach(() => {
  vi.clearAllMocks();
  ui.nameAvailable = true;
  ui.realNameCheck = false;
  ui.blockAtValidation = false;
  ui.emptyDefaults = false;
  ui.columns = [];
  ui.datasetEvals = [];
  ui.runConfigs = undefined;
  ui.sourceExperiment = null;
  ui.evalChoice = [];
  ui.sampleRows = [];
  ui.sampleTotal = 1;
  ui.store.prefill = undefined;
  ui.suggestion = {};
});
afterEach(cleanup);

describe("the default new-experiment form", () => {
  it("is not blocked and posts one default create body", async () => {
    api.post.mockResolvedValue({
      data: {
        status: true,
        result: "Experiment created successfully. experiment_id=0b5b7b9e-1111-4c8f-9a8e-0e2f8d1d2c3a",
      },
    });
    mountDrawer();
    const run = screen.getByRole("button", { name: /Run experiment/ });
    expect(run).toBeEnabled();
    expect(screen.queryByTestId("wizard-run-blocked")).not.toBeInTheDocument();
    fireEvent.click(run);
    await waitFor(() => expect(api.post).toHaveBeenCalledOnce());
    const [url, body] = api.post.mock.calls[0];
    expect(url).toBe("/model-hub/experiments/v2/");
    expect(body.name).toBe("Recovery experiment");
    expect(body).not.toHaveProperty("error_policy");
    expect(body).not.toHaveProperty("metadata");
    expect(body).not.toHaveProperty("limits");
    expect(body.prompt_config).toHaveLength(1);
    await waitFor(() => expect(ui.submitted).toHaveBeenCalledOnce());
  });
});

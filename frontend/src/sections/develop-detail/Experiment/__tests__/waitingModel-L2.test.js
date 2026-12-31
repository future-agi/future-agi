// options-truth L2 G3 (L4): how a waiting run is started, by its mode.
import { describe, expect, it } from "vitest";
import {
  CI_WORKFLOW_PATH,
  ciStepsOf,
  trayActionOf,
  waitingCopiesOf,
} from "../waitingModel";

const run = (execution, extra = {}) => ({
  run_id: "r1",
  label: "#4A",
  trials: 2,
  config: { kind: "code", framework: { id: "crewai" }, execution, ...extra },
});

describe("trayActionOf", () => {
  it("names the next step by where the run runs", () => {
    expect(trayActionOf(run({ mode: "local" }))).toEqual({
      kind: "run",
      label: "How to run",
    });
    expect(trayActionOf(run({ mode: "ci" }))).toEqual({
      kind: "ci",
      label: "Open the CI job",
    });
    expect(trayActionOf({ kind: "upload", target_type: "external" })).toEqual({
      kind: "upload",
      label: "How to upload",
    });
    ["sandbox", "remote", "platform"].forEach((mode) =>
      expect(trayActionOf(run({ mode }))).toBeNull(),
    );
    expect(trayActionOf(run({ mode: "local", machine_id: "m1" }))).toBeNull();
  });
});

describe("ciStepsOf", () => {
  it("reads the secrets, variables and triggers off the workflow", () => {
    const yaml = [
      "on:",
      "  pull_request:",
      "  workflow_dispatch:",
      "env:",
      "  FI_API_KEY: ${{ secrets.FI_API_KEY }}",
      "  OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}",
      "run: python run_and_upload.py --run ${{ vars.FI_RUN_ID }}",
    ].join("\n");
    expect(ciStepsOf(yaml)).toEqual([
      `Save the workflow as ${CI_WORKFLOW_PATH}`,
      "Add the repository secrets FI_API_KEY, OPENAI_API_KEY",
      "Set the repository variables FI_RUN_ID",
      "Run the workflow from the Actions tab or open a pull request; each row lands here as the job uploads it and is scored.",
    ]);
    expect(ciStepsOf("on:\n  push:\n")).toEqual([
      `Save the workflow as ${CI_WORKFLOW_PATH}`,
      "Push a commit; each row lands here as the job uploads it and is scored.",
    ]);
  });
});

describe("waitingCopiesOf", () => {
  const opts = { datasetId: "ds-1" };
  const upload = {
    label: "Copy upload command",
    text: "fagi experiments upload --file results.jsonl --run-id r1 --wait",
  };
  const id = { label: "Copy run ID", text: "r1" };
  it("copies the id and the run and upload lines of a one-try local run", () => {
    const r = { ...run({ mode: "local" }), trials: 1 };
    expect(waitingCopiesOf(r, opts)).toEqual([
      id,
      {
        label: "Copy run command",
        text: "fagi eval run --dataset-id ds-1 --run-id r1 agent.py:target",
      },
      upload,
    ]);
  });
  it("leaves out a command that needs a file from the closed drawer", () => {
    expect(waitingCopiesOf(run({ mode: "local" }), opts)).toEqual([id, upload]);
  });
  it("adds a CI run's workflow and the lines that name this run", () => {
    const copies = waitingCopiesOf(run({ mode: "ci" }), opts);
    expect(copies.map((c) => c.label)).toEqual([
      "Copy run ID",
      "Copy CI workflow",
      "Copy CI setup commands",
      "Copy upload command",
    ]);
    expect(copies[2].text).toContain("gh variable set FI_RUN_ID --body r1");
  });
  it("still offers the upload when the server sent no config", () => {
    expect(waitingCopiesOf({ run_id: "r1", kind: "run" }, opts)).toEqual([
      id,
      upload,
    ]);
  });
  it("gives a run that starts itself only its id", () => {
    expect(waitingCopiesOf(run({ mode: "sandbox" }), opts)).toEqual([id]);
    expect(waitingCopiesOf({}, opts)).toEqual([]);
  });
});

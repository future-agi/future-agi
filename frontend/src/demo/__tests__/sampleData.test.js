import { describe, expect, it } from "vitest";
import empties from "../empties.json";
import { createRouter } from "../router";
import { ROUTES } from "../routes";
import { ENVIRONMENTS } from "../data/world/environments";
import { EPOCHS } from "../data/world/epochs";
import { SOURCES } from "../data/world/sources";

const { answer } = createRouter(ROUTES, { empties });
const get = (path, params) => answer("get", path, params).data;
const store = ENVIRONMENTS.find((env) => env.key === "store");
const runs = () =>
  get(`/simulate/run-tests/${store.runTestId}/executions/`, {
    page: 1,
    limit: 50,
  }).results;

describe("sample data", () => {
  it("opens on a store agent with 40 scenarios", () => {
    const list = get("/simulate/api/harness-environments/");
    const row = list.results.find((one) => one.id === store.id);
    expect(row.name).toBe("Store support");
    expect(store.scenarios).toHaveLength(40);
  });

  it("gives a run the same score in the list, on its page and in Compare", () => {
    const finished = runs().filter((run) => run.status === "Completed");
    expect(finished.length).toBeGreaterThan(3);
    const compared = get(
      `/simulate/api/harness-environments/${store.id}/compare-runs/`,
      {
        runs: finished
          .map((run) => run.id)
          .slice(0, 8)
          .join(","),
      },
    );
    compared.runs.forEach(({ execution, scenario_pass_rate: rate }) => {
      const row = finished.find((run) => run.id === execution.id);
      const page = get(`/simulate/v3/test-executions/${row.id}/calls/`);
      expect(rate).toBe(row.scenario_pass_rate);
      expect(page.execution.scenario_pass_rate).toBe(row.scenario_pass_rate);
      expect(page.execution.ordinal).toBe(row.run_number);
      expect(page.execution.suite_version).toEqual(row.suite_version);
    });
  });

  it("pins every run to versions that exist", () => {
    ENVIRONMENTS.forEach((env) =>
      env.runs.forEach((run) => {
        const labels = (list) => list.map((one) => one.n);
        expect(labels(env.agentVersions)).toContain(run.agent);
        expect(labels(env.environmentVersions)).toContain(run.env);
        expect(labels(env.suiteVersions)).toContain(run.suite);
      }),
    );
  });

  it("points epochs and sources at real runs and scenarios", () => {
    const keys = store.scenarios.map((one) => one.key);
    expect(EPOCHS.length).toBeGreaterThan(0);
    EPOCHS.forEach((epoch) =>
      expect(store.runs.map((run) => run.n)).toContain(epoch.run),
    );
    SOURCES[store.id].forEach((source) =>
      source.citedBy.forEach((one) => expect(keys).toContain(one.key)),
    );
  });

  it("counts the live run the same way as its row", () => {
    const row = runs().find((run) => run.status === "Running");
    const live = get(`/simulate/v3/test-executions/${row.id}/live/`);
    expect(live.run.counts.passed).toBe(row.outcome_passed);
    expect(live.run.counts.total).toBe(row.calls);
  });

  // Last: it changes the sample data.
  it("turns accepted source changes into versions that History lists", () => {
    const base = `/simulate/api/harness-environments/${store.id}`;
    const file = get(`${base}/sources/`).sources.find(
      (one) => one.changed_upstream,
    );
    const path = `${base}/sources/${file.source_id}/changes/`;
    const review = get(path);
    const cited = file.used_by.map((one) => one.scenario_key);
    review.stale.forEach((one) => expect(cited).toContain(one.scenario_key));

    const body = {
      accepted: [...review.changes, ...review.stale].map((one) => one.id),
      expected_environment_version_id: review.expected_environment_version_id,
    };
    const saved = answer("post", `${path}accept/`, {}, body);
    const versions = get(`${base}/versions/`);
    expect(versions.environment[0]).toMatchObject({
      id: saved.data.environment_version.id,
      is_default: true,
    });
    expect(versions.suite[0].id).toBe(saved.data.suite_version.id);
    expect(versions.suite[0].scenario_count).toBe(40);
    expect(get(path).changes).toEqual([]);
    expect(answer("post", `${path}accept/`, {}, body).status).toBe(409);
  });
});

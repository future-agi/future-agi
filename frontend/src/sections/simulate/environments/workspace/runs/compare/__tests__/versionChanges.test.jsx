import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { renderWithRouter } from "src/utils/test-utils";

import { versionChanges } from "../versionChanges";
import VersionChangesNotice from "../VersionChangesNotice";

const version = (label) => label && { id: `id-${label}`, label };
const run = (ordinal, env, suite, isBaseline = false) => ({
  id: `run-${ordinal}`,
  ordinal,
  isBaseline,
  environmentVersion: version(env),
  suiteVersion: version(suite),
});
const show = (runs) =>
  renderWithRouter(<VersionChangesNotice envId="env-1" runs={runs} />, {
    route: "/",
  });

describe("versionChanges", () => {
  it("lists only the runs whose versions differ from the baseline's", () => {
    const changes = versionChanges([
      run(1, "v1", "v1", true),
      run(2, "v1", "v1"),
      run(3, "v1", "v2"),
      run(4, "v2", "v2"),
    ]);
    expect(changes.map((one) => one.run.ordinal)).toEqual([3, 4]);
    expect(changes[0].environment).toBeNull();
    expect(changes[0].scenarios).toMatchObject({ from: "v1", to: "v2" });
    expect(changes[1].environment).toMatchObject({ from: "v1", to: "v2" });
  });

  it("claims nothing about a run from before versioning", () => {
    expect(
      versionChanges([run(1, "v1", "v1", true), run(2, null, null)]),
    ).toEqual([]);
  });
});

describe("VersionChangesNotice", () => {
  it("says when only the scenarios were edited", () => {
    show([run(4, "v2", "v3", true), run(5, "v2", "v4")]);
    const notice = screen.getByTestId("compare-version-changes");
    expect(notice).toHaveTextContent(
      "Only the scenarios were edited between these runs.",
    );
    expect(notice).toHaveTextContent(
      "Run 5: scenarios v3 → v4, scenario edits only.",
    );
    expect(
      screen.getByRole("link", { name: "View changes for Run 5" }),
    ).toHaveAttribute(
      "href",
      "/dashboard/simulate/environments/env-1?tab=versions&version=suite:id-v4&against=id-v3",
    );
  });

  it("says when the environment changed, run by run", () => {
    show([run(5, "v2", "v4", true), run(6, "v3", "v4"), run(7, "v2", "v5")]);
    const notice = screen.getByTestId("compare-version-changes");
    expect(notice).toHaveTextContent("The environment changed");
    expect(notice).toHaveTextContent("Run 6: environment v2 → v3.");
    expect(notice).toHaveTextContent(
      "Run 7: scenarios v4 → v5, scenario edits only.",
    );
  });

  it("shows nothing when every run used the same versions", () => {
    show([run(1, "v1", "v1", true), run(2, "v1", "v1")]);
    expect(screen.queryByTestId("compare-version-changes")).toBeNull();
  });
});

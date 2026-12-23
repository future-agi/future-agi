import { QueryClient, type QueryKey } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";
import { harnessJobKeys } from "../harnessJobKeys";

describe("harnessJobKeys", () => {
  it("keeps the keys the job caches are stored under", () => {
    expect(harnessJobKeys.list()).toEqual(["harness-jobs"]);
    expect(harnessJobKeys.detail("job-1")).toEqual(["harness-job", "job-1"]);
  });

  it("refreshes one job without touching another job or the list", () => {
    const client = new QueryClient();
    const keys: QueryKey[] = [
      harnessJobKeys.detail("job-1"),
      harnessJobKeys.detail("job-2"),
      harnessJobKeys.list(),
    ];
    keys.forEach((queryKey) => client.setQueryData<object>(queryKey, {}));

    client.invalidateQueries({ queryKey: harnessJobKeys.detail("job-1") });

    expect(
      keys.map((queryKey) => client.getQueryState(queryKey)?.isInvalidated),
    ).toEqual([true, false, false]);
  });
});

import { matchRoutes } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { paths } from "src/routes/paths";
import { dashboardRoutes } from "../dashboard";

describe("OME-1632: Leaderboards dashboard route", () => {
  it.each([
    ["/dashboard/develop/leaderboards", "leaderboards", undefined],
    [
      "/dashboard/develop/leaderboards/board-one",
      "leaderboards/:leaderboardId",
      "board-one",
    ],
  ])("mounts %s before the dataset wildcard", (url, route, id) => {
    const leaf = matchRoutes(dashboardRoutes(null, null, {}), url).at(-1);
    expect(leaf.route.path).toBe(route);
    expect(leaf.params.leaderboardId).toBe(id);
  });

  it("publishes one shared path for navigation and board links", () => {
    expect(paths.dashboard.leaderboards).toBe(
      "/dashboard/develop/leaderboards",
    );
  });
});

import { Navigate, matchRoutes } from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";
import { paths } from "src/routes/paths";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { dashboardRoutes } from "../dashboard";

const CATCH_ALL = { path: "*" };
const LEADERBOARD_URLS = [
  "/dashboard/develop/leaderboards",
  "/dashboard/develop/leaderboards/board-one",
];

const routePaths = (url) =>
  matchRoutes([...dashboardRoutes(null, null, {}), CATCH_ALL], url).map(
    (match) => match.route.path,
  );

afterEach(() => setLaunchOverrideForTest(null));

describe("Leaderboards dashboard route", () => {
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

  it.each(LEADERBOARD_URLS)(
    "%s falls through to the standard 404 when the surface is off",
    (url) => {
      setLaunchOverrideForTest({
        launch: true,
        experimentsBasic: false,
        showUnreleased: false,
      });
      const leaf = matchRoutes(dashboardRoutes(null, null, {}), url).at(-1);
      expect(leaf.route.element.type).toBe(Navigate);
      expect(leaf.route.element.props.to).toBe("/404");
    },
  );

  it.each(LEADERBOARD_URLS)(
    "%s mounts the Leaderboards route when the surface is on",
    (url) => {
      setLaunchOverrideForTest({
        launch: true,
        experimentsBasic: true,
        showUnreleased: true,
      });
      expect(routePaths(url).at(-1)).toMatch(/^leaderboards/);
    },
  );

  it("publishes one shared path for navigation and board links", () => {
    expect(paths.dashboard.leaderboards).toBe(
      "/dashboard/develop/leaderboards",
    );
  });
});

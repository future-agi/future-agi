import type { ReadyWorld, WorldSuite } from "./readyWorld.types";

export const plural = (n: number, one: string, many = `${one}s`) =>
  `${n} ${n === 1 ? one : many}`;

export const isLockedBenchmark = (world: ReadyWorld) =>
  Boolean(world.benchmarkRelease?.isLocked);

export const displayNameOf = (world: ReadyWorld) =>
  (isLockedBenchmark(world) && world.benchmarkRelease?.benchmarkName) ||
  world.name;

export const suiteLabel = (suite: WorldSuite) =>
  suite.name.endsWith("_base") ? "Base suite" : suite.name;

export const suitesOf = (world: ReadyWorld) =>
  world.release?.suites?.length ? world.release.suites : [world.suite];

export const caseCountOf = (world: ReadyWorld, suite: WorldSuite) =>
  plural(suite.scenario_count, isLockedBenchmark(world) ? "task" : "scenario");

export const seededTablesOf = (world: ReadyWorld) =>
  Object.entries(world.records).filter(([, n]) => n > 0);

export const hasWorldDetails = (world: ReadyWorld) =>
  seededTablesOf(world).length > 0 ||
  world.toolList.length > 0 ||
  world.rules.length > 0 ||
  world.apps.length > 0;

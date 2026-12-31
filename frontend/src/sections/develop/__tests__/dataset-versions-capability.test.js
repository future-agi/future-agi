import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  datasetCaps,
  gridWritesClassic,
  setRealBackendForTests,
} from "../realBackendCaps";

const claim = vi.hoisted(() => ({ versions: false }));
// Declare the claim seam here only; visibility is deliberately independent.
// No launch registry entry or rollout state is changed by this test.
vi.mock("src/launch/launchSwitch", () => ({
  isLaunchBuild: () => true,
  launchState: () => ({
    launch: true,
    experimentsBasic: true,
    madeReal: new Set(claim.versions ? ["dataset.versions"] : []),
  }),
  surfaceShownIn: () => true,
}));

beforeEach(() => {
  claim.versions = false;
  setRealBackendForTests(true);
});
afterEach(() => setRealBackendForTests(null));

it("enables versioned writes and saved history for a declared versions capability", () => {
  claim.versions = true;
  expect(datasetCaps(true)).toMatchObject({
    real: true,
    gridWrites: "versioned",
    pendingChanges: true,
    saveVersion: true,
    selectionSplits: true,
    selectionExperiment: true,
    selectionGenerate: false,
    // A version saves a row's status and tags; the table read shows them.
    selectionStatusTags: true,
    selectionDownload: true,
  });
  expect(gridWritesClassic()).toBe(false);
});

it("keeps classic writes when versions are visible but not claimed", () => {
  expect(datasetCaps(true)).toMatchObject({
    real: true,
    gridWrites: "classic",
    pendingChanges: false,
    saveVersion: false,
    selectionSplits: true,
    selectionExperiment: true,
    selectionGenerate: false,
    selectionStatusTags: false,
    selectionDownload: true,
  });
  expect(gridWritesClassic()).toBe(true);
});

it("preserves versioned capabilities in the prototype", () => {
  expect(datasetCaps(false)).toMatchObject({
    real: false,
    gridWrites: "versioned",
    pendingChanges: true,
    saveVersion: true,
    selectionSplits: true,
    selectionExperiment: true,
    selectionGenerate: true,
    selectionStatusTags: true,
    selectionDownload: true,
  });
});

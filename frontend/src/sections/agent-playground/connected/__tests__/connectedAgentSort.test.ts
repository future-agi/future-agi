import { describe, it, expect } from "vitest";
import {
  sortConnectedAgents,
  type ConnectedAgentSortRow,
} from "../connectedAgentSort";

const ROWS: ConnectedAgentSortRow[] = [
  {
    id: "a1",
    name: "Zulu support",
    modality: "voice",
    direction: "inbound",
    source: "vapi",
    latestLabel: "v2",
    versionCount: 2,
    observeProject: { id: "p2", name: "zeta-prod" },
    environmentCount: 2,
    environments: [
      { id: "e1", name: "Env 1" },
      { id: "e2", name: "Env 2" },
    ],
    updatedAt: "2026-10-05T10:00:00Z",
    createdAt: "2026-09-01T10:00:00Z",
  },
  {
    id: "a2",
    name: "alpha bot",
    modality: "text",
    direction: null,
    source: "github",
    latestLabel: "v10",
    versionCount: 10,
    observeProject: { id: "p1", name: "alpha-prod" },
    environmentCount: 7,
    environments: [{ id: "e3", name: "Main" }],
    updatedAt: "2026-10-15T10:00:00Z",
    createdAt: "2026-10-10T10:00:00Z",
  },
  {
    id: "a3",
    name: "Middle agent",
    modality: "voice",
    direction: "outbound",
    source: "archive",
    latestLabel: "v1",
    versionCount: 1,
    observeProject: null,
    environmentCount: 0,
    environments: [],
    updatedAt: null,
    createdAt: "2026-08-15T10:00:00Z",
  },
  {
    id: "a4",
    name: "Beta agent",
    modality: null,
    direction: null,
    source: null,
    latestLabel: null,
    versionCount: 0,
    observeProject: null,
    environmentCount: 1,
    environments: [{ id: "e4", name: "ride-voice-agent" }],
    updatedAt: "2026-10-01T10:00:00Z",
    createdAt: null,
  },
];

const ids = (rows: ConnectedAgentSortRow[]) => rows.map((r) => r.id);

describe("sortConnectedAgents", () => {
  it("returns the original array untouched when sorting is empty", () => {
    expect(sortConnectedAgents(ROWS, [])).toBe(ROWS);
  });

  it("sorts by Agent name case-insensitively ascending and descending", () => {
    expect(ids(sortConnectedAgents(ROWS, [{ id: "name", desc: false }]))).toEqual(
      ["a2", "a4", "a3", "a1"],
    );
    expect(ids(sortConnectedAgents(ROWS, [{ id: "name", desc: true }]))).toEqual(
      ["a1", "a3", "a4", "a2"],
    );
  });

  it("sorts by Modality label and places missing modality last", () => {
    // Chat < Voice · Inbound < Voice · Outbound < null
    expect(
      ids(sortConnectedAgents(ROWS, [{ id: "modality", desc: false }])),
    ).toEqual(["a2", "a1", "a3", "a4"]);
    expect(
      ids(sortConnectedAgents(ROWS, [{ id: "modality", desc: true }])),
    ).toEqual(["a3", "a1", "a2", "a4"]);
  });

  it("sorts by Source label and places missing source last", () => {
    // GitHub < Upload < Vapi < null
    expect(
      ids(sortConnectedAgents(ROWS, [{ id: "source", desc: false }])),
    ).toEqual(["a2", "a3", "a1", "a4"]);
    expect(
      ids(sortConnectedAgents(ROWS, [{ id: "source", desc: true }])),
    ).toEqual(["a1", "a3", "a2", "a4"]);
  });

  it("sorts by Versions numerically (v10 > v2) with missing versions last", () => {
    expect(
      ids(sortConnectedAgents(ROWS, [{ id: "versions", desc: false }])),
    ).toEqual(["a3", "a1", "a2", "a4"]);
    expect(
      ids(sortConnectedAgents(ROWS, [{ id: "versions", desc: true }])),
    ).toEqual(["a2", "a1", "a3", "a4"]);
  });

  it("sorts by Tracing project name with unlinked rows last", () => {
    expect(
      ids(sortConnectedAgents(ROWS, [{ id: "tracingProject", desc: false }])),
    ).toEqual(["a2", "a1", "a3", "a4"]);
    expect(
      ids(sortConnectedAgents(ROWS, [{ id: "tracingProject", desc: true }])),
    ).toEqual(["a1", "a2", "a3", "a4"]);
  });

  it("sorts by Used in environment count ascending and descending", () => {
    expect(
      ids(sortConnectedAgents(ROWS, [{ id: "usedIn", desc: false }])),
    ).toEqual(["a3", "a4", "a1", "a2"]);
    expect(
      ids(sortConnectedAgents(ROWS, [{ id: "usedIn", desc: true }])),
    ).toEqual(["a2", "a1", "a4", "a3"]);
  });

  it("sorts by Last updated and Connected on timestamps with missing dates last", () => {
    expect(
      ids(sortConnectedAgents(ROWS, [{ id: "updatedAt", desc: false }])),
    ).toEqual(["a4", "a1", "a2", "a3"]);
    expect(
      ids(sortConnectedAgents(ROWS, [{ id: "updatedAt", desc: true }])),
    ).toEqual(["a2", "a1", "a4", "a3"]);

    expect(
      ids(sortConnectedAgents(ROWS, [{ id: "createdAt", desc: false }])),
    ).toEqual(["a3", "a1", "a2", "a4"]);
    expect(
      ids(sortConnectedAgents(ROWS, [{ id: "createdAt", desc: true }])),
    ).toEqual(["a2", "a1", "a3", "a4"]);
  });
});

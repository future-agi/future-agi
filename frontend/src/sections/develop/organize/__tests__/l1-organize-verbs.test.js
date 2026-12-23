// @vitest-environment jsdom
// Organize verbs follow their independent capabilities, not a bundled host.
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, renderHook, act } from "@testing-library/react";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";

vi.mock("src/utils/axios", () => ({
  default: { put: vi.fn(), get: vi.fn() },
  endpoints: {
    develop: { updateDataset: (id) => `/edit/${id}/` },
    agentPlayground: { listGraphs: "/graphs/" },
  },
}));
vi.mock("src/sections/common/ux/toast", () => ({
  notify: vi.fn(() => ({ undone: Promise.resolve(false) })),
  default: vi.fn(),
}));

const { default: useDatasetOrganize } = await import("../useDatasetOrganize");
const { useCommandStore, registeredCommands } = await import(
  "src/sections/common/CommandPalette/commandRegistry"
);
const { setRealBackendForTests } = await import(
  "src/sections/develop/realBackendCaps"
);

const DS = {
  id: "d1",
  name: "Golden",
  metadata: {},
  folder: "",
  agent_ids: [],
};

const organizeVerbs = () =>
  registeredCommands(useCommandStore.getState().sources).filter((c) =>
    String(c.id).startsWith("datasets.organize."),
  );

afterEach(() => {
  cleanup();
  setRealBackendForTests(null);
  setLaunchOverrideForTest(null);
});

describe("L1 organise verbs follow the list's organise capability", () => {
  // /api/capabilities/ reports no dataset_metadata, and the dataset settings
  // write (DatasetBehaviorRequestSerializer) takes no agent ids and drops
  // them, so the release offers neither door.
  it("the real set registers folders only, with a row active or selected", () => {
    setRealBackendForTests(true);
    setLaunchOverrideForTest({
      showUnreleased: false,
      launch: true,
      madeReal: [],
    });
    const { result } = renderHook(() =>
      useDatasetOrganize({ selected: [DS], active: DS, canEdit: true }),
    );
    expect(
      useCommandStore.getState().sources["datasets.organize"],
    ).toHaveLength(1);
    expect(organizeVerbs().map((command) => command.label)).toEqual([
      "Move to folder…",
    ]);
    for (const kind of ["metadata", "agents"]) {
      act(() => result.current.openFor(kind));
      expect(result.current.dialogs).toBeNull();
    }
    // The folder door opens its dialog.
    act(() => result.current.openFor("folder"));
    expect(result.current.dialogs).not.toBeNull();
  });

  it("metadata and agents come back with their own claims, beside folders", () => {
    setRealBackendForTests(true);
    setLaunchOverrideForTest({
      showUnreleased: false,
      launch: true,
      madeReal: ["list.organize.metadata", "list.organize.agents"],
    });
    const { result } = renderHook(() =>
      useDatasetOrganize({ selected: [DS], canEdit: true }),
    );
    expect(organizeVerbs().map((command) => command.label)).toEqual([
      "Set metadata…",
      "Move to folder…",
      "Attach to agents…",
    ]);
    act(() => result.current.openFor("folder"));
    expect(result.current.dialogs).not.toBeNull();
  });

  it("the prototype set still offers all three on the active row", () => {
    setRealBackendForTests(false);
    renderHook(() =>
      useDatasetOrganize({ selected: [], active: DS, canEdit: true }),
    );
    expect(organizeVerbs().map((c) => c.label)).toEqual([
      "Set metadata…",
      "Move to folder…",
      "Attach to agents…",
    ]);
  });
});

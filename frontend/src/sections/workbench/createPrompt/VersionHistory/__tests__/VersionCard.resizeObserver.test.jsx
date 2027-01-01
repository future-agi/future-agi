import React from "react";
import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { PromptWorkbenchContext } from "../../WorkbenchContext";
import VersionCard from "../VersionCard";

vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("src/components/custom-model-tools", () => ({ default: () => null }));
vi.mock("src/components/custom-model-dropdown/CustomModelDropdown", () => ({
  default: () => null,
}));
vi.mock("src/components/custom-model-options/CustomModelOptions", () => ({
  default: () => null,
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock("../LabelDropdown/LabelDropdown", () => ({ default: () => null }));
vi.mock("../LabelDropdown/PromptLabel", () => ({ default: () => null }));

function makeVersion(labels) {
  return {
    id: "v-1",
    template_name: "Support prompt",
    template_version: "V1",
    is_draft: false,
    created_at: "2026-11-10T12:00:00Z",
    labels,
    variable_names: {},
  };
}

function wrapCard(version) {
  return (
    <PromptWorkbenchContext.Provider
      value={{ onRestoreVersion: vi.fn(), selectedVersions: [] }}
    >
      <VersionCard version={version} />
    </PromptWorkbenchContext.Provider>
  );
}

describe("VersionCard ResizeObserver cleanup", () => {
  let instances;
  let originalResizeObserver;

  beforeEach(() => {
    instances = [];
    originalResizeObserver = window.ResizeObserver;
    window.ResizeObserver = class TrackingResizeObserver {
      constructor(callback) {
        this.callback = callback;
        this.observed = [];
        this.disconnected = false;
        this.observe = vi.fn((el) => {
          this.observed.push(el);
        });
        this.disconnect = vi.fn(() => {
          this.disconnected = true;
        });
        instances.push(this);
      }
    };
  });

  afterEach(() => {
    window.ResizeObserver = originalResizeObserver;
  });

  it("disconnects previous observers on label changes and on unmount", () => {
    const { rerender, unmount } = render(
      wrapCard(makeVersion([{ id: "l1", name: "production" }])),
    );

    expect(instances).toHaveLength(1);
    expect(instances[0].observe).toHaveBeenCalledTimes(1);
    expect(instances[0].disconnected).toBe(false);

    rerender(
      wrapCard(
        makeVersion([
          { id: "l1", name: "production" },
          { id: "l2", name: "staging" },
        ]),
      ),
    );

    expect(instances).toHaveLength(2);
    expect(instances[0].disconnect).toHaveBeenCalledTimes(1);
    expect(instances[0].disconnected).toBe(true);
    expect(instances[1].disconnected).toBe(false);

    rerender(wrapCard(makeVersion([])));
    expect(instances).toHaveLength(3);
    expect(instances[1].disconnect).toHaveBeenCalledTimes(1);
    expect(instances[2].disconnected).toBe(false);

    // Only the latest observer stays active; old ones cannot report stale labels.
    const active = instances.filter((obs) => !obs.disconnected);
    expect(active).toHaveLength(1);
    act(() => {
      active[0].callback();
    });
    expect(screen.queryByText(/^\+\d+$/)).toBeNull();

    unmount();
    expect(instances[2].disconnect).toHaveBeenCalledTimes(1);
    expect(instances.every((obs) => obs.disconnected)).toBe(true);
  });

  it("renders cleanly when window.ResizeObserver is unavailable", () => {
    window.ResizeObserver = undefined;
    expect(() =>
      render(wrapCard(makeVersion([{ id: "l1", name: "production" }]))),
    ).not.toThrow();
    expect(screen.getByText("Support prompt")).toBeInTheDocument();
  });
});

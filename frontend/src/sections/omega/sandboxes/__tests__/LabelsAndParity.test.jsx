import React from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { createSandboxesApi } from "../api/sandboxesApi";
import CreateSandboxDrawer from "../create/CreateSandboxDrawer";
import OverviewTab from "../detail/OverviewTab";
import SnapshotsTab from "../detail/SnapshotsTab";
import {
  buildCreatePayload,
  initialForm,
  parseMetadataInput,
  validateForm,
} from "../lib/createForm";
import {
  availableLabelFilters,
  filterSandboxes,
  matchesSearch,
  sandboxLabels,
} from "../list/listView";
import { CAPS, CAPS_V2, PROVIDER, fakeApi, renderSandboxes, sandboxView } from "./helpers";
import { session, workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: SandboxesListPage } = await import("../SandboxesListPage");

beforeEach(() => {
  Object.assign(session, {
    state: "ready",
    code: null,
    title: null,
    message: null,
    retryAfter: null,
  });
});

describe("Sandboxes label helpers and listView filtering", () => {
  it("extracts sorted labels, builds filter counts, searches and filters by label", () => {
    const s1 = sandboxView({
      id: "sbx_a",
      name: "alpha",
      metadata: { team: "evals", env: "prod" },
    });
    const s2 = sandboxView({
      id: "sbx_b",
      name: "beta",
      state: "hibernated",
      labels: { env: "staging" },
    });
    const s3 = sandboxView({ id: "sbx_c", name: "gamma" });

    expect(sandboxLabels(s1)).toEqual([
      { key: "env", value: "prod", tag: "env=prod" },
      { key: "team", value: "evals", tag: "team=evals" },
    ]);
    expect(sandboxLabels(s3)).toEqual([]);

    expect(availableLabelFilters([s1, s2, s3])).toEqual([
      { key: "env", value: "prod", tag: "env=prod", count: 1 },
      { key: "env", value: "staging", tag: "env=staging", count: 1 },
      { key: "team", value: "evals", tag: "team=evals", count: 1 },
    ]);

    expect(matchesSearch(s1, "team=evals")).toBe(true);
    expect(matchesSearch(s1, "env:prod")).toBe(true);
    expect(matchesSearch(s1, "evals")).toBe(true);
    expect(matchesSearch(s3, "evals")).toBe(false);

    expect(filterSandboxes([s1, s2, s3], { labels: ["env=prod"] })).toEqual([s1]);
    expect(
      filterSandboxes([s1, s2, s3], {
        states: ["hibernated"],
        labels: ["env=staging"],
      }),
    ).toEqual([s2]);
    expect(
      filterSandboxes([s1, s2, s3], { labels: ["env=prod", "env=staging"] }),
    ).toEqual([]);
  });
});

describe("Sandboxes list, detail, snapshot retention, and coding-agent UI parity", () => {
  it("renders label pills and interactive label filter chips in SandboxesListPage", async () => {
    const prod = sandboxView({
      id: "sbx_111111111111111111111111",
      name: "prod-runner",
      metadata: { env: "prod", tier: "gpu" },
    });
    const dev = sandboxView({
      id: "sbx_222222222222222222222222",
      name: "dev-runner",
      metadata: { env: "dev" },
    });
    const plain = sandboxView({
      id: "sbx_333333333333333333333333",
      name: "plain-runner",
    });

    const api = fakeApi({
      list: vi.fn(async () => ({
        sandboxes: [prod, dev, plain],
        caps: CAPS,
        provider: PROVIDER,
      })),
    });

    renderSandboxes(<SandboxesListPage />, { api });
    const rows = await screen.findAllByTestId("sandbox-row");
    expect(rows).toHaveLength(3);
    expect(within(rows[0]).getByTestId("sandbox-row-labels")).toHaveTextContent(
      "env=prod",
    );
    expect(within(rows[2]).queryByTestId("sandbox-row-labels")).toBeNull();

    const filterGroup = screen.getByTestId("sandboxes-label-filters");
    expect(filterGroup).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("sandboxes-label-filter-env=prod"));

    await waitFor(() => {
      expect(screen.getAllByTestId("sandbox-row")).toHaveLength(1);
    });
    expect(screen.getByTestId("sandboxes-count")).toHaveTextContent(
      "Showing 1 of 3 sandboxes",
    );

    fireEvent.click(screen.getByTestId("sandboxes-clear-filters"));
    expect(screen.getAllByTestId("sandbox-row")).toHaveLength(3);
  });

  it("renders labels in OverviewTab only when metadata/labels are present", () => {
    const labeled = sandboxView({ metadata: { env: "prod", job: "sweep-4" } });
    const { unmount } = renderSandboxes(
      <OverviewTab sandbox={labeled} caps={CAPS_V2} />,
    );
    expect(screen.getByTestId("overview-labels")).toHaveTextContent("env=prod");
    expect(screen.getByTestId("overview-labels")).toHaveTextContent("job=sweep-4");
    unmount();

    renderSandboxes(<OverviewTab sandbox={sandboxView()} caps={CAPS_V2} />);
    expect(screen.queryByTestId("overview-labels")).toBeNull();
  });

  it("renders snapshot retention metadata in SnapshotsTab when present", async () => {
    const api = fakeApi({
      snapshots: vi.fn(async () => [
        {
          id: "snap_retained",
          createdAt: "2026-12-01T12:00:00.000Z",
          expiresAt: "2026-12-15T12:00:00.000Z",
          mode: "full",
          contentAddress: { sha256: "abc123def4567890" },
        },
        {
          id: "snap_days",
          createdAt: "2026-12-02T12:00:00.000Z",
          retentionDays: 14,
          contentAddress: { artifactId: "art_999888777" },
        },
        {
          id: "snap_plain",
          createdAt: "2026-12-03T12:00:00.000Z",
          contentAddress: { artifactId: "art_111222333" },
        },
      ]),
    });

    renderSandboxes(<SnapshotsTab sandbox={sandboxView()} />, { api });
    const retentionNodes = await screen.findAllByTestId("snapshot-retention");
    expect(retentionNodes).toHaveLength(2);
    expect(retentionNodes[0].textContent).toMatch(/Memory \+ filesystem · Retained until /);
    expect(retentionNodes[1].textContent).toBe("Retained 14d");
  });

  it("validates optional create labels, builds metadata payload, and registers coding-agent template", async () => {
    expect(parseMetadataInput("")).toEqual({ metadata: {}, error: null });
    expect(parseMetadataInput("env=prod, team=evals")).toEqual({
      metadata: { env: "prod", team: "evals" },
      error: null,
    });
    expect(parseMetadataInput("missing_equals").error).toBeTruthy();
    expect(parseMetadataInput("_bad=1").error).toBeTruthy();

    const baseForm = initialForm(CAPS_V2);
    // Server without reported metadata capability: validateForm skips metadata and buildCreatePayload omits it.
    expect(buildCreatePayload({ ...baseForm, metadataText: "env=prod" }, CAPS_V2).metadata).toBeUndefined();
    expect(
      validateForm({ ...baseForm, metadataText: "bad_entry" }, CAPS_V2)
        .metadataText,
    ).toBeUndefined();

    // Server reporting metadata capability: validation enforces server rules and payload carries metadata.
    const CAPS_WITH_META = { ...CAPS_V2, features: { metadata: true } };
    expect(
      validateForm({ ...baseForm, metadataText: "bad_entry" }, CAPS_WITH_META)
        .metadataText,
    ).toBeTruthy();
    expect(
      buildCreatePayload({ ...baseForm, metadataText: "env=prod" }, CAPS_WITH_META)
        .metadata,
    ).toEqual({ env: "prod" });

    const { unmount: unmountGated } = renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={CAPS_V2}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
      { api: fakeApi() },
    );
    expect(screen.queryByTestId("create-metadata")).toBeNull();
    unmountGated();

    const omegaJson = vi.fn(async () => ({
      sandboxes: [],
      caps: {
        canCreate: true,
        features: { metadata: true },
        images: ["omega/python-3.12:latest", "omega/coding-agent:latest"],
      },
    }));
    const api = createSandboxesApi({ omegaJson, prototypeBuild: true });
    const list = await api.list({ metadata: "env=prod" });
    expect(omegaJson).toHaveBeenCalledWith(
      "/workspace/sandboxes",
      expect.objectContaining({ query: { metadata: "env=prod" } }),
    );
    const codingAgent = list.caps.templates.find(
      (tpl) => tpl.id === "coding-agent",
    );
    expect(codingAgent).toMatchObject({
      id: "coding-agent",
      name: "Coding Agent",
      image: "omega/coding-agent:latest",
      sizeHint: "medium",
    });

    const createSpy = vi.fn(async () => sandboxView());
    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={list.caps}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
      { api: fakeApi({ create: createSpy }) },
    );
    expect(screen.getByText(/do not include secrets/i)).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("create-template-coding-agent"));
    fireEvent.change(screen.getByTestId("create-metadata"), {
      target: { value: "env=staging, owner=qa" },
    });
    fireEvent.click(screen.getByTestId("create-submit"));

    await waitFor(() => expect(createSpy).toHaveBeenCalledTimes(1));
    expect(createSpy.mock.calls[0][0]).toMatchObject({
      template: "coding-agent",
      metadata: { env: "staging", owner: "qa" },
    });
  });
});

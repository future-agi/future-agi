import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { render } from "src/utils/test-utils";
import { MOCK_WORLD } from "src/api/simulate-environments/_fixtures/world";
import { harnessDetailToEnvironment } from "src/api/simulate-environments/harnessDetail";
import { readyEnvironmentFrom } from "src/sections/simulate/environments/buildDrawer/readyEnvironments";
import ReadyEnvironmentPanel from "src/sections/simulate/environments/buildDrawer/starts/ReadyEnvironmentPanel";
import WorkspacePanels from "../../WorkspacePanels";
import OverviewPanel from "../OverviewPanel";

const mockNavigate = vi.fn();
vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => mockNavigate };
});

vi.mock("src/api/simulate-environments/runs", () => ({
  useEnvironmentRuns: () => ({
    runs: [],
    count: 0,
    isLoading: false,
    error: null,
  }),
}));

vi.mock("src/api/simulate-environments/fixRuns", async (importOriginal) => ({
  ...(await importOriginal()),
  useEnvironmentFixRuns: () => ({ data: { items: [], total: 0 } }),
}));

vi.mock(
  "src/api/simulate-environments/designReview",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useDesignReview: vi.fn(() => ({ data: undefined })),
  }),
);

vi.mock("../../agents/AgentVersionsPanel", () => ({
  default: ({ env }) => <div data-testid="agent-versions-panel">{env.id}</div>,
}));

vi.mock("../LockedVersionCard", () => ({
  default: ({ envId }) => <div data-testid="locked-version-card">{envId}</div>,
}));

vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: () => ({
    data: { items: [], total: 0 },
    isLoading: false,
  }),
}));

vi.mock("src/api/harness/releases", () => ({
  HARNESS_RELEASES_KEY: ["harness-releases"],
  useHarnessReleases: () => ({ data: [], isLoading: false }),
  createHarnessAdaptation: vi.fn(),
  createHarnessCustomization: vi.fn(),
  useHarnessReleaseFit: () => ({}),
}));

const IMAGE_DIGEST = `sha256:${"0123456789abcdef".repeat(4)}`;
const PINNED_IMAGE = `ghcr.io/acme/returns-desk@${IMAGE_DIGEST}`;
const CONTAINER_IMAGE_PAYLOAD = {
  image_ref: PINNED_IMAGE,
  digest: IMAGE_DIGEST,
  runtime: "postgres_rest",
  inspected_at: "2026-12-03T10:15:00Z",
};

describe("Container image provenance (OverviewPanel, harnessDetail & readyEnvironments)", () => {
  beforeEach(() => {
    mockNavigate.mockReset();
    window.__FUTURE_AGI_CONFIG__ = {
      VITE_CONTAINER_IMAGE_WORLDS_ENABLED: "true",
    };
  });

  afterEach(() => {
    delete window.__FUTURE_AGI_CONFIG__;
  });

  it("maps overview.container_image in harnessDetailToEnvironment", () => {
    const { env } = harnessDetailToEnvironment({
      id: "env-img-1",
      overview: {
        id: "env-img-1",
        name: "returns_desk",
        agent_type: "chat",
        status: "completed",
        stage: "completed",
        container_image: CONTAINER_IMAGE_PAYLOAD,
      },
      contract: null,
      world: null,
      settings: {},
    });

    expect(env.containerImage).toEqual({
      imageRef: PINNED_IMAGE,
      digest: IMAGE_DIGEST,
      runtime: "postgres_rest",
      inspectedAt: "2026-12-03T10:15:00Z",
    });

    const withoutImage = harnessDetailToEnvironment({
      id: "env-plain-1",
      overview: { id: "env-plain-1", name: "plain_world", agent_type: "chat" },
    });
    expect(withoutImage.env.containerImage).toBeNull();
  });

  it("displays Image digest, Inspected date, Runtime, and Re-inspect action in OverviewPanel", () => {
    const onReinspectImage = vi.fn();
    render(
      <OverviewPanel
        env={{
          ...MOCK_WORLD,
          containerImage: {
            imageRef: PINNED_IMAGE,
            digest: IMAGE_DIGEST,
            runtime: "postgres_rest",
            inspectedAt: "2026-12-03T10:15:00Z",
          },
        }}
        envState={{ agent: { via: "endpoint", typeId: "livekit", values: {} } }}
        onGo={vi.fn()}
        onReinspectImage={onReinspectImage}
        agentConnected
      />,
    );

    expect(screen.getByText("Image digest")).toBeInTheDocument();
    expect(
      screen.getByText(`${IMAGE_DIGEST.slice(0, 19)}…`),
    ).toBeInTheDocument();
    expect(screen.getByText("Inspected")).toBeInTheDocument();
    expect(screen.getByText("Dec 3, 2026")).toBeInTheDocument();
    expect(screen.getByText("Runtime")).toBeInTheDocument();
    expect(
      screen.getByText("Postgres database + REST API"),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Re-inspect image" }));
    expect(onReinspectImage).toHaveBeenCalledTimes(1);
    expect(onReinspectImage.mock.calls[0][0]).toEqual({
      imageRef: PINNED_IMAGE,
      digest: IMAGE_DIGEST,
      runtime: "postgres_rest",
      inspectedAt: "2026-12-03T10:15:00Z",
    });
  });

  it("omits image provenance facts in OverviewPanel for non-image environments", () => {
    render(
      <OverviewPanel
        env={MOCK_WORLD}
        envState={{ agent: { via: "endpoint", typeId: "livekit", values: {} } }}
        onGo={vi.fn()}
        agentConnected
      />,
    );

    expect(screen.queryByText("Image digest")).toBeNull();
    expect(screen.queryByText("Inspected")).toBeNull();
    expect(screen.queryByText("Runtime")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Re-inspect image" }),
    ).toBeNull();
  });

  it("preserves container_image on readyEnvironmentFrom and renders it in ReadyEnvironmentPanel", () => {
    const release = {
      id: "rel-img-1",
      name: "returns_desk",
      digest: `sha256:${"b".repeat(64)}`,
      system: false,
      tools: [{ name: "get_order", description: "Reads an order" }],
      policy: { parameters: [], agent_rules: [] },
      suites: [{ id: "suite-1", name: "returns_desk_base", scenario_count: 6 }],
      catalogue: {
        title: "Returns desk",
        summary: "Built from your pinned image",
        channel: "chat",
        records: { orders: 120 },
      },
      container_image: CONTAINER_IMAGE_PAYLOAD,
    };

    const world = readyEnvironmentFrom(release);
    expect(world.containerImage).toEqual({
      imageRef: PINNED_IMAGE,
      digest: IMAGE_DIGEST,
      runtime: "postgres_rest",
      inspectedAt: "2026-12-03T10:15:00Z",
    });

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <ReadyEnvironmentPanel
          item={{
            id: `world:${world.id}:world`,
            name: world.name,
            world,
            initialTab: "world",
          }}
        />
      </QueryClientProvider>,
    );

    expect(screen.getByText(/Private container image/)).toBeInTheDocument();
    expect(screen.getByText("Image digest")).toBeInTheDocument();
    expect(
      screen.getByText(`${IMAGE_DIGEST.slice(0, 19)}…`),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Postgres database + REST API"),
    ).toBeInTheDocument();
    expect(screen.getByText("Dec 3, 2026")).toBeInTheDocument();
  });

  it("wires Re-inspect image in WorkspacePanels to open BuildEnvironmentDrawer prefilled", () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <WorkspacePanels
          env={{
            ...MOCK_WORLD,
            name: "Returns Desk",
            containerImage: {
              imageRef: PINNED_IMAGE,
              digest: IMAGE_DIGEST,
              runtime: "postgres_rest",
              inspectedAt: "2026-12-03T10:15:00Z",
            },
          }}
          envState={{
            agent: { via: "endpoint", typeId: "livekit", values: {} },
          }}
          patch={vi.fn()}
          tab="overview"
          onTabChange={vi.fn()}
        />
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Re-inspect image" }));
    expect(mockNavigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments?build=container-image",
      {
        state: {
          initialContainerImage: {
            worldName: "returns_desk",
            runtime: "postgres_rest",
          },
        },
      },
    );
  });
});

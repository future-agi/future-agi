import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type {
  ClientLibrariesResponse,
  ClientLibraryItem,
  ClientNotice,
  ClientRegistryEntry,
} from "src/api/developer/clientLibraries";
import { validateContractedResponse } from "src/api/contracts/openapi-contract";
import ClientLibrariesSection from "../ClientLibrariesSection";
import ClientMigrationDrawer from "../ClientMigrationDrawer";
import ClientNoticeBanner from "../ClientNoticeBanner";
import DeveloperPage from "../DeveloperPage";
import {
  formatNoticeDate,
  UNIDENTIFIED_CLIENT_TOOLTIP,
} from "../clientLifecycle";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get },
  endpoints: {
    accounts: { clients: "/accounts/clients/" },
  },
}));

const NOW_ISO = new Date(Date.now() - 2 * 60 * 60 * 1000).toISOString();

const SAMPLE_REGISTRY: ClientRegistryEntry[] = [
  {
    id: "python-sdk",
    name: "Python SDK",
    package: "futureagi",
    language: "python",
    status: "current",
    import_patterns: ["fi.platform", "from fi import Client"],
    unsupported_from: null,
    removed_in: null,
    guide_url: null,
    replacement_id: null,
  },
  {
    id: "python-handwritten",
    name: "Python SDK modules",
    package: "futureagi",
    language: "python",
    status: "deprecated",
    import_patterns: ["fi.datasets", "fi.prompt", "fi.kb"],
    unsupported_from: "2027-06-15",
    removed_in: null,
    guide_url: "https://docs.futureagi.com/docs/sdk/migrate/python-modules",
    replacement_id: "python-sdk",
  },
  {
    id: "alk",
    name: "Agent learning kit",
    package: "agent-learning-kit",
    language: "python",
    status: "maintained",
    import_patterns: ["fi.alk"],
    unsupported_from: null,
    removed_in: null,
    guide_url: null,
    replacement_id: null,
  },
];

const SAMPLE_NOTICE: ClientNotice = {
  client_id: "python-handwritten",
  client_name: "Python SDK modules",
  package: "futureagi",
  replacement: {
    id: "python-sdk",
    name: "Python SDK",
    package: "futureagi",
  },
  status: "deprecated",
  unsupported_from: "2027-06-15",
  removed_in: null,
  guide_url: "https://docs.futureagi.com/docs/sdk/migrate/python-modules",
  import_notice:
    "futureagi: fi.datasets, fi.prompt are deprecated · fixes stop 15 Jun 2027 · https://docs.futureagi.com/docs/sdk/migrate/python-modules",
  migration: [
    {
      label: "Read a dataset",
      old: "Dataset.get_dataset_config(name)",
      new: "client.datasets.get(dataset_id)",
    },
    {
      label: "Create the client",
      old: "Dataset(fi_api_key=KEY, fi_secret_key=SECRET)",
      new: "Client()  # reads FI_API_KEY and FI_SECRET_KEY",
    },
  ],
  rollback_pin: "futureagi<1.0",
};

const ALL_STATUS_CLIENTS: ClientLibraryItem[] = [
  {
    id: "python-handwritten",
    name: "Python SDK modules",
    package: "futureagi",
    language: "python",
    version: "0.9.1",
    status: "deprecated",
    unsupported_from: "2027-06-15",
    removed_in: null,
    replacement: { id: "python-sdk", name: "Python SDK", package: "futureagi" },
    guide_url: "https://docs.futureagi.com/docs/sdk/migrate/python-modules",
    last_seen_at: NOW_ISO,
  },
  {
    id: "typescript-handwritten",
    name: "TypeScript SDK modules",
    package: "@future-agi/sdk",
    language: "typescript",
    version: "0.4.1",
    status: "unsupported",
    unsupported_from: "2026-01-15",
    removed_in: null,
    replacement: {
      id: "typescript-sdk",
      name: "TypeScript SDK",
      package: "@future-agi/sdk",
    },
    guide_url: "https://docs.futureagi.com/docs/sdk/migrate/typescript-modules",
    last_seen_at: NOW_ISO,
  },
  {
    id: "gateway-python",
    name: "Gateway Python SDK",
    package: "agentcc",
    language: "python",
    version: "1.0.0",
    status: "removed",
    unsupported_from: "2026-01-15",
    removed_in: "2.0.0",
    replacement: { id: "python-sdk", name: "Python SDK", package: "futureagi" },
    guide_url: "https://docs.futureagi.com/docs/sdk/migrate/gateway",
    last_seen_at: NOW_ISO,
  },
  {
    id: "python-sdk",
    name: "Python SDK",
    package: "futureagi",
    language: "python",
    version: "0.9.1",
    status: "current",
    unsupported_from: null,
    removed_in: null,
    replacement: null,
    guide_url: null,
    last_seen_at: NOW_ISO,
  },
  {
    id: "alk",
    name: "Agent learning kit",
    package: "agent-learning-kit",
    language: "python",
    version: "0.6.1",
    status: "maintained",
    unsupported_from: null,
    removed_in: null,
    replacement: null,
    guide_url: null,
    last_seen_at: NOW_ISO,
  },
  {
    id: "unidentified",
    name: "Unidentified client",
    package: "",
    language: null,
    version: "",
    status: "unidentified",
    unsupported_from: null,
    removed_in: null,
    replacement: null,
    guide_url: null,
    last_seen_at: NOW_ISO,
  },
];

function renderWithQuery(ui: React.ReactElement) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
  );
}

describe("clientLifecycle helpers", () => {
  it("formats calendar dates without timezone drift", () => {
    expect(formatNoticeDate("2027-06-15")).toBe("15 Jun 2027");
    expect(formatNoticeDate("2026-01-01")).toBe("1 Jan 2026");
    expect(formatNoticeDate(null)).toBe("");
  });
});

describe("ClientLibrariesSection", () => {
  it("renders every client lifecycle status, unidentified tooltip, and CLI footer", () => {
    render(
      <ClientLibrariesSection
        clients={ALL_STATUS_CLIENTS}
        registry={SAMPLE_REGISTRY}
        isLoading={false}
        isError={false}
      />,
    );

    expect(screen.getByText("Client libraries")).toBeVisible();
    expect(screen.getByText("Clients seen in your API traffic")).toBeVisible();
    expect(screen.getByText("Deprecated · stops 15 Jun 2027")).toBeVisible();
    expect(screen.getByText("No longer supported")).toBeVisible();
    expect(screen.getByText("Removed in agentcc 2.0.0")).toBeVisible();
    expect(screen.getAllByText("Calls still work")).toHaveLength(2);
    expect(screen.getByText("Current")).toBeVisible();
    expect(screen.getByText("Maintained")).toBeVisible();
    expect(screen.getByText("Unidentified client")).toBeVisible();
    expect(screen.getByLabelText(UNIDENTIFIED_CLIENT_TOOLTIP)).toBeVisible();
    expect(
      screen.getByLabelText("Modules: fi.datasets, fi.prompt, fi.kb"),
    ).toBeVisible();
    expect(screen.getByText("fagi doctor --clients")).toBeVisible();
  });

  it("renders loading skeleton, empty state, and inline error retry", () => {
    const { rerender } = render(
      <ClientLibrariesSection
        clients={[]}
        registry={[]}
        isLoading
        isError={false}
      />,
    );
    expect(screen.getByRole("progressbar")).toBeVisible();

    rerender(
      <ClientLibrariesSection
        clients={[]}
        registry={[]}
        isLoading={false}
        isError={false}
      />,
    );
    expect(
      screen.getByText("No API-key traffic in the last 30 days."),
    ).toBeVisible();

    const onRetry = vi.fn();
    rerender(
      <ClientLibrariesSection
        clients={[]}
        registry={[]}
        isLoading={false}
        isError
        onRetry={onRetry}
      />,
    );
    expect(screen.getByText("Could not load client libraries")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });
});

describe("ClientNoticeBanner", () => {
  it("stays hidden when notice is null", () => {
    const { container } = render(
      <ClientNoticeBanner notice={null} onOpenGuide={vi.fn()} />,
    );
    expect(container.firstChild).toBeNull();
  });

  it("renders warning tone before unsupported_from with no Mark as migrated button", () => {
    const onOpenGuide = vi.fn();
    render(
      <ClientNoticeBanner notice={SAMPLE_NOTICE} onOpenGuide={onOpenGuide} />,
    );

    const banner = screen.getByRole("alert");
    expect(banner).toHaveAttribute("data-notice-tone", "warning");
    expect(
      screen.getByText("Python SDK modules in use · fixes stop 15 Jun 2027"),
    ).toBeVisible();
    expect(screen.queryByText(/Mark as migrated/i)).not.toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: "Open migration guide" }),
    );
    expect(onOpenGuide).toHaveBeenCalledTimes(1);
  });

  it("renders error tone when unsupported or removed", () => {
    const { rerender } = render(
      <ClientNoticeBanner
        notice={{ ...SAMPLE_NOTICE, status: "unsupported" }}
        onOpenGuide={vi.fn()}
      />,
    );
    expect(screen.getByRole("alert")).toHaveAttribute(
      "data-notice-tone",
      "danger",
    );
    expect(
      screen.getByText(
        "Python SDK modules no longer supported · calls still work",
      ),
    ).toBeVisible();

    rerender(
      <ClientNoticeBanner
        notice={{
          ...SAMPLE_NOTICE,
          status: "removed",
          removed_in: "1.0.0",
        }}
        onOpenGuide={vi.fn()}
      />,
    );
    expect(screen.getByRole("alert")).toHaveAttribute(
      "data-notice-tone",
      "danger",
    );
    expect(
      screen.getByText(
        "Python SDK modules removed in futureagi 1.0.0 · calls still work",
      ),
    ).toBeVisible();
  });
});

describe("ClientMigrationDrawer", () => {
  it("renders import notice, migration table, doctor check, rollback pin, and omits codemod and Mark as migrated", () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });

    render(
      <ClientMigrationDrawer open notice={SAMPLE_NOTICE} onClose={vi.fn()} />,
    );

    expect(screen.getByText("Move off Python SDK modules")).toBeVisible();
    expect(
      screen.getByText(
        "futureagi → Python SDK (futureagi) · fixes stop 15 Jun 2027",
      ),
    ).toBeVisible();
    expect(screen.getByText("Printed on import")).toBeVisible();
    expect(screen.getByText("1. What changes")).toBeVisible();
    expect(screen.getByText("Dataset.get_dataset_config(name)")).toBeVisible();
    expect(screen.getByText("client.datasets.get(dataset_id)")).toBeVisible();
    expect(screen.getByText("2. Check compatibility")).toBeVisible();
    expect(screen.getByText("fagi doctor --clients")).toBeVisible();
    expect(screen.getByText("3. Rolling back")).toBeVisible();
    expect(
      screen.getByText("Re-pin to roll back · works until 15 Jun 2027"),
    ).toBeVisible();
    expect(screen.getByText("futureagi<1.0")).toBeVisible();
    expect(
      screen.getByText("Not affected: traceAI, agent learning kit"),
    ).toBeVisible();
    expect(screen.getByRole("link", { name: "Full guide" })).toHaveAttribute(
      "href",
      SAMPLE_NOTICE.guide_url,
    );

    expect(screen.queryByText(/codemod/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Mark as migrated/i)).not.toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: "Copy compatibility check command" }),
    );
    expect(writeText).toHaveBeenCalledWith("fagi doctor --clients");
  });
});

describe("DeveloperPage", () => {
  beforeEach(() => vi.clearAllMocks());

  it("hides banner when v1 registry has no deprecated client in use", async () => {
    const payload: ClientLibrariesResponse = {
      window_days: 30,
      clients: [ALL_STATUS_CLIENTS[3]],
      notice: null,
      registry: SAMPLE_REGISTRY,
    };
    mocks.get.mockResolvedValue({ data: payload });
    renderWithQuery(<DeveloperPage />);

    expect(await screen.findByText("Python SDK")).toBeVisible();
    expect(screen.getByText("Current")).toBeVisible();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("opens migration drawer from the notice banner", async () => {
    const payload: ClientLibrariesResponse = {
      window_days: 30,
      clients: [ALL_STATUS_CLIENTS[0]],
      notice: SAMPLE_NOTICE,
      registry: SAMPLE_REGISTRY,
    };
    mocks.get.mockResolvedValue({ data: payload });
    renderWithQuery(<DeveloperPage />);

    const openBtn = await screen.findByRole("button", {
      name: "Open migration guide",
    });
    fireEvent.click(openBtn);
    expect(
      await screen.findByText("Move off Python SDK modules"),
    ).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() => {
      expect(
        screen.queryByText("Move off Python SDK modules"),
      ).not.toBeInTheDocument();
    });
  });

  it("keeps the Developer page header visible when the client libraries API fails", async () => {
    mocks.get.mockRejectedValue(new Error("network down"));
    renderWithQuery(<DeveloperPage />);

    expect(screen.getByRole("heading", { name: "Developer" })).toBeVisible();
    expect(
      await screen.findByText("Could not load client libraries"),
    ).toBeVisible();
  });
});

describe("GET /accounts/clients/ OpenAPI Zod contract", () => {
  it("accepts both clean v1 null-notice and active-notice payloads", () => {
    const config = { method: "get", url: "/accounts/clients/" };

    const cleanV1: ClientLibrariesResponse = {
      window_days: 30,
      clients: [ALL_STATUS_CLIENTS[3], ALL_STATUS_CLIENTS[5]],
      notice: null,
      registry: SAMPLE_REGISTRY,
    };
    expect(
      validateContractedResponse({ config, status: 200, data: cleanV1 }).ok,
    ).toBe(true);

    const deprecatedPayload: ClientLibrariesResponse = {
      window_days: 30,
      clients: ALL_STATUS_CLIENTS,
      notice: SAMPLE_NOTICE,
      registry: SAMPLE_REGISTRY,
    };
    expect(
      validateContractedResponse({
        config,
        status: 200,
        data: deprecatedPayload,
      }).ok,
    ).toBe(true);
  });
});

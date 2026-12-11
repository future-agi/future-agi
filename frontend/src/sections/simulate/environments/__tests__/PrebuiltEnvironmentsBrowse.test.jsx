import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";

const navigate = vi.fn();
const axiosGet = vi.fn();

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => navigate };
});

vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "Member" }),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => axiosGet(...args),
    post: vi.fn(),
  },
}));

const { default: PrebuiltEnvironmentsBrowse } = await import(
  "../PrebuiltEnvironmentsBrowse"
);

const renderBrowse = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <PrebuiltEnvironmentsBrowse />
    </QueryClientProvider>,
  );

describe("PrebuiltEnvironmentsBrowse", () => {
  beforeEach(() => {
    window.history.pushState(
      {},
      "",
      "/dashboard/simulate/environments/templates",
    );
    navigate.mockReset();
    axiosGet.mockReset();
    axiosGet.mockResolvedValue({
      data: {
        results: [
          {
            id: "entry-clinic",
            entry_key: "release:clinic_scheduling",
            name: "Clinic front desk",
            tagline: "Appointment scheduling with triage rules.",
            source_kind: "futureagi",
            source_label: "Future AGI",
            source_host: "Future AGI",
            source_url: null,
            agent_type: "voice",
            agent_type_label: "Voice",
            task_type: "scheduling",
            task_type_label: "Scheduling",
            category: "healthcare",
            category_label: "Healthcare",
            support_status: "ready_to_run",
            support_label: "Ready to run",
            support_note: "",
            can_run: true,
            tasks_count: 120,
            splits: ["train", "validation", "test"],
            split_counts: { train: 80, validation: 20, test: 20 },
            rl_access: "rl_ready",
            rl_access_label: "RL ready",
            release_version: "1.0.0",
            release_status: "locked",
            release_status_label: "Locked release",
            usage_count: 42,
            interest_count: 0,
            user_requested: false,
            is_user_added: false,
            system: true,
            created_at: "2026-10-01T00:00:00Z",
            release: null,
          },
        ],
        total: 1,
        filtered_total: 1,
        facets: {},
      },
    });
  });

  it("renders the full Environment Catalogue in standalone page mode and navigates back to environments", async () => {
    renderBrowse();

    expect(await screen.findByText("Clinic front desk")).toBeInTheDocument();
    expect(
      document.querySelector('[data-catalogue-surface="page"]'),
    ).not.toBeNull();
    expect(screen.queryByRole("button", { name: "Close" })).toBeNull();
    expect(
      screen.getByText("120 tasks · Train / Validation / Test · RL ready"),
    ).toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: "Back to environments" }),
    );
    expect(navigate).toHaveBeenCalledWith("/dashboard/simulate/environments");
  });
});

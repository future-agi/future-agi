import React from "react";
import PropTypes from "prop-types";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { matchPrefillEvaluation } from "../components/AlertSettingsForm";
import { parsePrefillFilters, parsePrefillNotices } from "../AlertsView";
import {
  resetAlertStoreState,
  useAlertStore,
} from "../store/useAlertStore";
import Alerts from "src/sections/alerts/Alerts";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { VIEWER_CANT_CREATE_ALERTS } from "src/sections/projects/runPermission";

const snackMocks = vi.hoisted(() => ({ enqueueSnackbar: vi.fn() }));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: snackMocks.enqueueSnackbar,
}));

vi.mock("react-helmet-async", () => ({
  Helmet: ({ children }) => <>{children}</>,
}));

vi.mock("../components/AlertsListView/AlertsListView", () => ({
  default: () => <div data-testid="alerts-list-stub" />,
}));

vi.mock("../components/EmptyAlerts", () => ({
  default: () => <div data-testid="empty-alerts-stub" />,
}));

vi.mock("../components/CreateAlertsDrawer", () => ({
  default: ({ open }) =>
    open ? <div data-testid="create-alerts-drawer-stub" /> : null,
}));

vi.mock("../components/ConfirmAlertsDialog", () => ({
  default: () => null,
}));

vi.mock("src/components/page-header", () => ({
  default: ({ title }) => <h1>{title}</h1>,
}));

vi.mock("src/sections/alerts/component/SelectProject", () => {
  const SelectProjectStub = ({ open, onChange, onAction, onClose }) =>
    open ? (
      <div data-testid="select-project-modal-stub">
        <button
          type="button"
          onClick={() => {
            onChange("proj-1");
            onAction();
          }}
        >
          Confirm project
        </button>
        <button type="button" onClick={onClose}>
          Cancel project
        </button>
      </div>
    ) : null;
  SelectProjectStub.propTypes = {
    open: PropTypes.bool,
    onChange: PropTypes.func,
    onAction: PropTypes.func,
    onClose: PropTypes.func,
  };
  return { default: SelectProjectStub };
});

describe("matchPrefillEvaluation", () => {
  const evaluations = [
    { id: "eval-cfg-1", name: "Tone Check" },
    {
      id: "eval-cfg-2",
      name: "Groundedness",
      eval_template_name: "Faithfulness",
    },
  ];

  it("matches by exact evaluation id first", () => {
    expect(matchPrefillEvaluation(evaluations, "eval-cfg-2")).toEqual(
      evaluations[1],
    );
  });

  it("matches by case-insensitive evaluation or template name", () => {
    expect(matchPrefillEvaluation(evaluations, "  tone check ")).toEqual(
      evaluations[0],
    );
    expect(matchPrefillEvaluation(evaluations, "faithfulness")).toEqual(
      evaluations[1],
    );
  });

  it("returns null when no evaluation matches", () => {
    expect(matchPrefillEvaluation(evaluations, "Missing Eval")).toBeNull();
    expect(matchPrefillEvaluation([], "Tone Check")).toBeNull();
  });
});

describe("useAlertStore prefillMetric lifecycle", () => {
  beforeEach(() => {
    resetAlertStoreState();
  });

  it("preserves prefillMetric across project-modal confirm so AlertSettingsForm can consume it once", () => {
    const store = useAlertStore.getState();
    store.initializeWithMainPage(true);
    store.setPrefillMetric("Tone Check");
    store.handleOpenProjectModal();

    // Confirm path: select project, close project modal, open create drawer.
    store.handleProjectChange("proj-1");
    store.handleCloseProjectModal();
    store.handleStartCreatingAlerts();

    expect(useAlertStore.getState().openCreateAlerts).toBe(true);
    expect(useAlertStore.getState().prefillMetric).toBe("Tone Check");

    // One-shot consumption in AlertSettingsForm clears prefillMetric.
    useAlertStore.getState().setPrefillMetric("");
    expect(useAlertStore.getState().prefillMetric).toBe("");
  });

  it("clears prefillMetric on project-modal cancel, create-drawer close, and store reset", () => {
    // Cancel path clears prefillMetric before closing project modal.
    useAlertStore.getState().setPrefillMetric("Tone Check");
    useAlertStore.getState().setPrefillMetric("");
    useAlertStore.getState().handleCloseProjectModal();
    expect(useAlertStore.getState().prefillMetric).toBe("");

    // Closing create drawer clears any unconsumed prefillMetric.
    useAlertStore.getState().setPrefillMetric("Tone Check");
    useAlertStore.getState().handleCloseCreateAlert();
    expect(useAlertStore.getState().prefillMetric).toBe("");

    // Full store reset clears prefillMetric.
    useAlertStore.getState().setPrefillMetric("Groundedness");
    resetAlertStoreState();
    expect(useAlertStore.getState().prefillMetric).toBe("");
  });
});

describe("Alerts main page URL prefill ordering", () => {
  beforeEach(() => {
    resetAlertStoreState();
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.runOnlyPendingTimers();
    vi.useRealTimers();
    resetAlertStoreState();
  });

  it("opens SelectProject first on /dashboard/alerts?create=1 and opens step 2 with prefillMetric after confirming", () => {
    render(
      <MemoryRouter
        initialEntries={[
          "/dashboard/alerts?create=1&metric_type=evaluation_metrics&metric=Tone+Check",
        ]}
      >
        <Routes>
          <Route path="/dashboard/alerts" element={<Alerts />} />
        </Routes>
      </MemoryRouter>,
    );

    expect(useAlertStore.getState()).toMatchObject({
      openSelectProjectModal: true,
      openCreateAlerts: false,
      alertType: "evaluation_metrics",
      prefillMetric: "Tone Check",
    });

    fireEvent.click(screen.getByRole("button", { name: "Confirm project" }));
    act(() => {
      vi.advanceTimersByTime(150);
    });

    expect(useAlertStore.getState()).toMatchObject({
      openSelectProjectModal: false,
      openCreateAlerts: true,
      selectedProject: "proj-1",
      currentTab: 1,
      alertType: "evaluation_metrics",
      prefillMetric: "Tone Check",
    });
  });

  it("clears prefillMetric when cancelling SelectProject", () => {
    render(
      <MemoryRouter
        initialEntries={[
          "/dashboard/alerts?create=1&metric_type=evaluation_metrics&metric=Tone+Check",
        ]}
      >
        <Routes>
          <Route path="/dashboard/alerts" element={<Alerts />} />
        </Routes>
      </MemoryRouter>,
    );

    expect(useAlertStore.getState().prefillMetric).toBe("Tone Check");
    fireEvent.click(screen.getByRole("button", { name: "Cancel project" }));
    expect(useAlertStore.getState()).toMatchObject({
      openSelectProjectModal: false,
      openCreateAlerts: false,
      prefillMetric: "",
    });
  });

  it("opens CreateAlertsDrawer directly with project, metric_type, name, filters, and notices from dashboard widgets", () => {
    const filters = JSON.stringify({
      observation_type: ["llm"],
      span_attributes_filters: [
        {
          column_id: "attributes.env",
          filter_config: {
            filter_type: "text",
            filter_op: "equals",
            filter_value: "prod",
            col_type: "SPAN_ATTRIBUTE",
          },
        },
      ],
    });
    const notices = JSON.stringify(["Filter not carried over: Model."]);
    render(
      <MemoryRouter
        initialEntries={[
          `/dashboard/alerts?create=1&metric_type=span_response_time&project=proj-9&name=Latency+alert&filters=${encodeURIComponent(filters)}&prefill_notice=${encodeURIComponent(notices)}`,
        ]}
      >
        <Routes>
          <Route path="/dashboard/alerts" element={<Alerts />} />
        </Routes>
      </MemoryRouter>,
    );

    expect(useAlertStore.getState()).toMatchObject({
      openSelectProjectModal: false,
      openCreateAlerts: true,
      selectedProject: "proj-9",
      currentTab: 1,
      alertType: "span_response_time",
      prefillMetricType: "span_response_time",
      prefillName: "Latency alert",
      prefillNotices: ["Filter not carried over: Model."],
      prefillFilters: {
        observation_type: ["llm"],
        span_attributes_filters: [
          {
            column_id: "attributes.env",
            filter_config: {
              filter_type: "text",
              filter_op: "equals",
              filter_value: "prod",
              col_type: "SPAN_ATTRIBUTE",
            },
          },
        ],
      },
    });
  });

  it("lands on step 2 after selecting a project when metric_type is pre-filled without metric", () => {
    render(
      <MemoryRouter
        initialEntries={[
          "/dashboard/alerts?create=1&metric_type=daily_cost&name=Cost+alert",
        ]}
      >
        <Routes>
          <Route path="/dashboard/alerts" element={<Alerts />} />
        </Routes>
      </MemoryRouter>,
    );

    expect(useAlertStore.getState()).toMatchObject({
      openSelectProjectModal: true,
      openCreateAlerts: false,
      alertType: "daily_cost",
      prefillMetricType: "daily_cost",
      prefillName: "Cost alert",
    });

    fireEvent.click(screen.getByRole("button", { name: "Confirm project" }));
    act(() => {
      vi.advanceTimersByTime(150);
    });

    expect(useAlertStore.getState()).toMatchObject({
      openSelectProjectModal: false,
      openCreateAlerts: true,
      selectedProject: "proj-1",
      currentTab: 1,
      alertType: "daily_cost",
      prefillName: "Cost alert",
    });
  });

  it("drops malformed or unsafe filter entries and caps prefill notices safely", () => {
    expect(parsePrefillFilters("{not-json")).toBeNull();
    expect(parsePrefillFilters("[]")).toBeNull();
    expect(parsePrefillFilters("{}")).toBeNull();
    expect(
      parsePrefillFilters(
        JSON.stringify({
          observation_type: [{ bad: true }, null, "unknown_type", "LLM"],
          span_attributes_filters: [
            null,
            {},
            { column_id: "env", filter_config: null },
            {
              column_id: "env",
              filter_config: {
                filter_type: "text",
                filter_op: "equals",
                filter_value: "prod",
              },
            },
          ],
        }),
      ),
    ).toEqual({
      observation_type: ["llm"],
      span_attributes_filters: [
        {
          column_id: "env",
          filter_config: {
            filter_type: "text",
            filter_op: "equals",
            filter_value: "prod",
            col_type: "SPAN_ATTRIBUTE",
          },
        },
      ],
    });

    expect(parsePrefillNotices("{bad")).toEqual([]);
    expect(parsePrefillNotices(JSON.stringify(["ok", 123, null, ""]))).toEqual([
      "ok",
    ]);
  });

  describe("Viewer role gating on ?create=1 deep links", () => {
    beforeEach(() => {
      resetAlertStoreState();
      snackMocks.enqueueSnackbar.mockClear();
    });

    it.each(["Viewer", "workspace_viewer"])(
      "blocks ?create=1 prefill and notifies %s without opening project picker or drawer",
      (role) => {
        render(
          <AuthContext.Provider value={{ role, authenticated: true }}>
            <MemoryRouter
              initialEntries={[
                "/dashboard/alerts?create=1&metric_type=evaluation_metrics&metric=Tone+Check",
              ]}
            >
              <Routes>
                <Route path="/dashboard/alerts" element={<Alerts />} />
              </Routes>
            </MemoryRouter>
          </AuthContext.Provider>,
        );

        const state = useAlertStore.getState();
        expect(state.openSelectProjectModal).toBe(false);
        expect(state.openCreateAlerts).toBe(false);
        expect(state.prefillMetric).toBe("");
        expect(
          screen.queryByTestId("select-project-modal-stub"),
        ).not.toBeInTheDocument();
        expect(
          screen.queryByTestId("create-alerts-drawer-stub"),
        ).not.toBeInTheDocument();
        expect(snackMocks.enqueueSnackbar).toHaveBeenCalledWith(
          VIEWER_CANT_CREATE_ALERTS,
          { variant: "info" },
        );
      },
    );

    it("blocks direct ?create=1&project=proj-1 drawer open for Viewer", () => {
      render(
        <AuthContext.Provider value={{ role: "Viewer", authenticated: true }}>
          <MemoryRouter
            initialEntries={[
              "/dashboard/alerts?create=1&project=proj-1&metric_type=evaluation_metrics",
            ]}
          >
            <Routes>
              <Route path="/dashboard/alerts" element={<Alerts />} />
            </Routes>
          </MemoryRouter>
        </AuthContext.Provider>,
      );

      expect(useAlertStore.getState().openCreateAlerts).toBe(false);
      expect(
        screen.queryByTestId("create-alerts-drawer-stub"),
      ).not.toBeInTheDocument();
      expect(snackMocks.enqueueSnackbar).toHaveBeenCalledWith(
        VIEWER_CANT_CREATE_ALERTS,
        { variant: "info" },
      );
    });

    it("still allows ?create=1 prefill when role is not yet known", () => {
      render(
        <AuthContext.Provider value={{ role: undefined, authenticated: true }}>
          <MemoryRouter
            initialEntries={[
              "/dashboard/alerts?create=1&metric_type=evaluation_metrics&metric=Tone+Check",
            ]}
          >
            <Routes>
              <Route path="/dashboard/alerts" element={<Alerts />} />
            </Routes>
          </MemoryRouter>
        </AuthContext.Provider>,
      );

      expect(useAlertStore.getState().openSelectProjectModal).toBe(true);
      expect(useAlertStore.getState().prefillMetric).toBe("Tone Check");
      expect(snackMocks.enqueueSnackbar).not.toHaveBeenCalled();
    });
  });
});

import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  userEvent,
  waitFor,
} from "src/utils/test-utils";

import {
  buildCreateSavedViewPayload,
  buildUpdateSavedViewPayload,
  serializeSavedViewConfig,
} from "src/api/project/saved-views";
import { ObserveHeaderContext } from "src/sections/project/context/ObserveHeaderContext";
import ViewConfigModal from "src/components/observe-tabs/ViewConfigModal";
import {
  TraceCustomDisplayCard,
  TraceTemplateCell,
} from "../TraceCustomDisplaySection";
import {
  extractTraceFields,
  matchesDisplayTemplate,
  renderTraceWithTemplate,
  validateDisplayTemplate,
} from "../traceDisplayTemplate";

const mockCreate = vi.fn();
const mockUpdate = vi.fn();

vi.mock("src/api/project/saved-views", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useCreateSavedView: () => ({ mutate: mockCreate, isPending: false }),
    useUpdateSavedView: () => ({ mutate: mockUpdate, isPending: false }),
    useGetSavedViews: () => ({ data: { custom_views: [] } }),
  };
});

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "user-1" } }),
}));

const SAMPLE_LIST_ROW = {
  trace_id: "tr_abc123",
  trace_name: "chat.completion",
  status: "OK",
  model: "openai/gpt-4o-mini",
  input: "Summarize Q4 metrics",
  output: "Revenue grew 18% QoQ.",
  latency: "420ms",
  attributes: { "custom.region": "us-central1" },
};

const SAMPLE_DETAIL_PAYLOAD = {
  trace: { id: "tr_detail_99", name: "rag.answer", status: "OK" },
  summary: { total_duration_ms: 1234, total_tokens: 142 },
  span: {
    name: "rag.answer",
    status: "OK",
    latency_ms: 1234,
    span_attributes: {
      "customer.tier": "gold",
      "llm.model_name": "openai/gpt-4o-mini",
      "input.value": "What is our SLA?",
      "output.value": "99.95% uptime.",
    },
  },
};

describe("traceDisplayTemplate engine & safe fallback", () => {
  it("interpolates trace list and detail fields and ignores prototype keys", () => {
    const templateCfg = {
      enabled: true,
      mode: "template",
      template: "{{name}} [{{custom.region}}]: {{input}} => {{output}} {{__proto__}}",
      fields: [],
      match_field: "name",
      match_value: "chat",
      fallback_mode: "raw",
    };
    const res = renderTraceWithTemplate(SAMPLE_LIST_ROW, templateCfg);
    expect(res.usedFallback).toBe(false);
    expect(res.matched).toBe(true);
    expect(res.rendered).toBe(
      "chat.completion [us-central1]: Summarize Q4 metrics => Revenue grew 18% QoQ.",
    );

    const detailFields = extractTraceFields(SAMPLE_DETAIL_PAYLOAD);
    expect(detailFields.model).toBe("openai/gpt-4o-mini");
    expect(detailFields.input).toBe("What is our SLA?");
    expect(detailFields.output).toBe("99.95% uptime.");
    expect(detailFields.latency).toBe(1234);
  });

  it("renders identical output for trace list rows and trace detail payloads", () => {
    const flatListRow = {
      trace_id: "tr_detail_99",
      trace_name: "rag.answer",
      status: "OK",
      latency: 1234,
      "customer.tier": "gold",
    };
    const structuredCfg = {
      enabled: true,
      mode: "structured",
      fields: ["customer.tier", "latency"],
      fallback_mode: "raw",
    };
    const listStructured = renderTraceWithTemplate(flatListRow, structuredCfg);
    const detailStructured = renderTraceWithTemplate(
      SAMPLE_DETAIL_PAYLOAD,
      structuredCfg,
    );
    expect(listStructured.usedFallback).toBe(false);
    expect(detailStructured.usedFallback).toBe(false);
    expect(detailStructured.rendered).toBe(listStructured.rendered);
    expect(detailStructured.rendered).toBe("customer.tier: gold · latency: 1234");

    const templateCfg = {
      enabled: true,
      mode: "template",
      template: "Tier {{customer.tier}} in {{latency}}ms",
      fallback_mode: "raw",
    };
    const listTemplate = renderTraceWithTemplate(flatListRow, templateCfg);
    const detailTemplate = renderTraceWithTemplate(
      SAMPLE_DETAIL_PAYLOAD,
      templateCfg,
    );
    expect(listTemplate.usedFallback).toBe(false);
    expect(detailTemplate.usedFallback).toBe(false);
    expect(detailTemplate.rendered).toBe("Tier gold in 1234ms");
    expect(listTemplate.rendered).toBe("Tier gold in 1234ms");

    expect(
      matchesDisplayTemplate(SAMPLE_DETAIL_PAYLOAD, {
        match_field: "customer.tier",
        match_value: "gold",
      }),
    ).toBe(true);
  });

  it("falls back safely to raw trace for missing, invalid, unmatched, or throwing render paths", () => {
    // Missing template
    const missing = renderTraceWithTemplate(SAMPLE_LIST_ROW, null);
    expect(missing.usedFallback).toBe(true);
    expect(missing.rendered).toContain("chat.completion");

    // Invalid unbalanced placeholder
    expect(
      validateDisplayTemplate({
        enabled: true,
        mode: "template",
        template: "{{name",
      }).valid,
    ).toBe(false);
    const invalid = renderTraceWithTemplate(SAMPLE_LIST_ROW, {
      enabled: true,
      mode: "template",
      template: "{{name",
    });
    expect(invalid.usedFallback).toBe(true);
    expect(invalid.rendered).toContain("chat.completion");

    // Unmatched trace falls back to raw trace
    const unmatched = renderTraceWithTemplate(SAMPLE_LIST_ROW, {
      enabled: true,
      mode: "template",
      template: "{{name}} -> {{output}}",
      match_field: "status",
      match_value: "ERROR",
    });
    expect(unmatched.matched).toBe(false);
    expect(unmatched.usedFallback).toBe(true);
    expect(unmatched.rendered).toContain("tr_abc123");

    // Throwing property getter never crashes renderer
    const hostileRow = {
      trace_id: "tr_boom",
      get name() {
        throw new Error("corrupt getter");
      },
    };
    const safe = renderTraceWithTemplate(hostileRow, {
      enabled: true,
      mode: "template",
      template: "{{name}}",
    });
    expect(safe.usedFallback).toBe(true);
    expect(typeof safe.rendered).toBe("string");
  });
});

describe("saved-views API serialization preserves display_template", () => {
  it("keeps display_template through create and update payload builders", () => {
    const displayTemplate = {
      enabled: true,
      mode: "template",
      template: "{{name}}: {{output}}",
      fields: [],
      match_field: "",
      match_value: "",
      fallback_mode: "raw",
    };
    expect(
      serializeSavedViewConfig({ display_template: displayTemplate }),
    ).toEqual({ display_template: displayTemplate });

    const created = buildCreateSavedViewPayload({
      project_id: "proj-1",
      name: "Custom View",
      tab_type: "traces",
      config: { display_template: displayTemplate },
    });
    expect(created.config.display_template).toEqual(displayTemplate);

    const updated = buildUpdateSavedViewPayload({
      config: { display_template: displayTemplate },
    });
    expect(updated.config.display_template).toEqual(displayTemplate);
  });
});

describe("ViewConfigModal custom display template editor, preview, and persistence", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockUpdate.mockReset();
  });

  const renderModal = (props, getViewConfig = () => ({ display: { viewMode: "graph" } })) =>
    render(
      <ObserveHeaderContext.Provider
        value={{
          headerConfig: {
            gridApi: {
              getDisplayedRowAtIndex: (idx) =>
                idx === 0 ? { data: SAMPLE_LIST_ROW } : null,
            },
          },
          setHeaderConfig: () => {},
          activeViewConfig: null,
          setActiveViewConfig: () => {},
          registerGetViewConfig: () => {},
          getViewConfig,
        }}
      >
        <ViewConfigModal
          open
          onClose={vi.fn()}
          projectId="proj-1"
          {...props}
        />
      </ObserveHeaderContext.Provider>,
    );

  it("shows live preview from current trace data and persists display_template on create", async () => {
    renderModal({ mode: "create" });

    fireEvent.change(screen.getByLabelText("Name *"), {
      target: { value: "Summary View" },
    });
    fireEvent.click(screen.getByLabelText("Custom trace display template"));

    const preview = screen.getByTestId("display-template-preview");
    expect(preview).toHaveTextContent(
      "chat.completion — Summarize Q4 metrics -> Revenue grew 18% QoQ.",
    );

    fireEvent.change(screen.getByLabelText("Display template"), {
      target: { value: "{{model}} | {{output}}" },
    });
    expect(preview).toHaveTextContent("openai/gpt-4o-mini | Revenue grew 18% QoQ.");

    fireEvent.click(screen.getByText("Create"));
    await waitFor(() => expect(mockCreate).toHaveBeenCalledTimes(1));

    const payload = mockCreate.mock.calls[0][0];
    expect(payload.config.display_template).toEqual({
      enabled: true,
      mode: "template",
      template: "{{model}} | {{output}}",
      fields: ["name", "status", "input", "output", "latency"],
      match_field: "",
      match_value: "",
      fallback_mode: "raw",
    });
  });

  it("rehydrates saved display_template on reopen and preserves edits on update", async () => {
    const savedTemplate = {
      enabled: true,
      mode: "template",
      template: "{{name}} :: {{status}}",
      fields: ["name", "status"],
      match_field: "status",
      match_value: "OK",
      fallback_mode: "raw",
    };

    renderModal(
      {
        mode: "edit",
        initialValues: {
          id: "view-42",
          name: "Existing Template View",
          tab_type: "traces",
          visibility: "project",
          config: {
            display: { viewMode: "graph" },
            display_template: savedTemplate,
          },
        },
      },
      () => ({ display: { viewMode: "graph" } }),
    );

    expect(screen.getByLabelText("Display template")).toHaveValue(
      "{{name}} :: {{status}}",
    );
    expect(screen.getByTestId("display-template-preview")).toHaveTextContent(
      "chat.completion :: OK",
    );

    fireEvent.change(screen.getByLabelText("Display template"), {
      target: { value: "{{name}} ({{latency}})" },
    });
    fireEvent.click(screen.getByText("Save"));
    await waitFor(() => expect(mockUpdate).toHaveBeenCalledTimes(1));

    const payload = mockUpdate.mock.calls[0][0];
    expect(payload.id).toBe("view-42");
    expect(payload.config.display_template.template).toBe("{{name}} ({{latency}})");
  });

  it("adds a field typed after a comma at the end of Trace fields", async () => {
    renderModal({
      mode: "edit",
      // A list row (SavedViewListSerializer).
      initialValues: {
        id: "7d1e5a90-2b3c-4d5e-8f60-718293a4b5c6",
        name: "Fields View",
        tab_type: "traces",
        visibility: "personal",
        position: 1,
        icon: null,
        created_by: {
          id: "8e1d2c3b-4a59-4687-90ab-cdef01234567",
          name: "Owner",
          email: "owner@example.com",
        },
        created_at: "2026-12-01T10:00:00Z",
        updated_at: "2026-12-02T10:00:00Z",
        config: {
          display: { viewMode: "graph" },
          // Every key validate_display_template stores.
          display_template: {
            enabled: true,
            mode: "structured",
            template: "",
            fields: ["name", "latency"],
            match_field: "",
            match_value: "",
            fallback_mode: "raw",
          },
        },
      },
    });

    const input = screen.getByLabelText("Trace fields");
    expect(input).toHaveValue("name, latency");

    await userEvent.type(input, ", ");
    expect(input).toHaveValue("name, latency, ");
    await userEvent.type(input, "model");
    expect(input).toHaveValue("name, latency, model");

    fireEvent.click(screen.getByText("Save"));
    await waitFor(() => expect(mockUpdate).toHaveBeenCalledTimes(1));
    expect(mockUpdate.mock.calls[0][0].config.display_template.fields).toEqual([
      "name",
      "latency",
      "model",
    ]);
  });
});

describe("Trace list and detail surfaces render custom templates with safe fallback", () => {
  it("renders TraceTemplateCell for matching rows and falls back to raw trace when invalid", () => {
    const { rerender } = render(
      <TraceTemplateCell
        data={SAMPLE_LIST_ROW}
        displayTemplate={{
          enabled: true,
          mode: "template",
          template: "{{name}} -> {{output}}",
          fallback_mode: "raw",
        }}
      />,
    );
    const cell = screen.getByTestId("trace-list-template-cell");
    expect(cell).toHaveTextContent("chat.completion -> Revenue grew 18% QoQ.");
    expect(cell).not.toHaveTextContent("Raw");

    rerender(
      <TraceTemplateCell
        data={SAMPLE_LIST_ROW}
        displayTemplate={{
          enabled: true,
          mode: "template",
          template: "{{unclosed",
          fallback_mode: "raw",
        }}
      />,
    );
    expect(screen.getByTestId("trace-list-template-cell")).toHaveTextContent("Raw");
    expect(screen.getByTestId("trace-list-template-cell")).toHaveTextContent(
      "chat.completion",
    );
  });

  it("renders TraceCustomDisplayCard in trace detail and falls back safely to raw trace on invalid template", () => {
    const { rerender } = render(
      <TraceCustomDisplayCard
        traceData={SAMPLE_DETAIL_PAYLOAD}
        displayTemplate={{
          enabled: true,
          mode: "structured",
          fields: ["name", "model", "output"],
          fallback_mode: "raw",
        }}
      />,
    );
    const card = screen.getByTestId("trace-detail-custom-display");
    expect(card).toHaveTextContent("name: rag.answer");
    expect(card).toHaveTextContent("model: openai/gpt-4o-mini");
    expect(card).toHaveTextContent("output: 99.95% uptime.");
    expect(screen.queryByTestId("trace-detail-template-fallback")).toBeNull();

    rerender(
      <TraceCustomDisplayCard
        traceData={SAMPLE_DETAIL_PAYLOAD}
        displayTemplate={{
          enabled: true,
          mode: "structured",
          fields: ["customer.tier", "latency"],
          fallback_mode: "raw",
        }}
      />,
    );
    const detailCard = screen.getByTestId("trace-detail-custom-display");
    expect(detailCard).toHaveTextContent("customer.tier: gold");
    expect(detailCard).toHaveTextContent("latency: 1234");
    expect(screen.queryByTestId("trace-detail-template-fallback")).toBeNull();

    rerender(
      <TraceCustomDisplayCard
        traceData={SAMPLE_DETAIL_PAYLOAD}
        displayTemplate={{
          enabled: true,
          mode: "template",
          template: "{{nonexistent_only}}",
          fallback_mode: "raw",
        }}
      />,
    );
    expect(screen.getByTestId("trace-detail-template-fallback")).toHaveTextContent(
      "Raw trace fallback",
    );
    expect(screen.getByTestId("trace-detail-custom-display")).toHaveTextContent(
      "rag.answer",
    );
  });
});

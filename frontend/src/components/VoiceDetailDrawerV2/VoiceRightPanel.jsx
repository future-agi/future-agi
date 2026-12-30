import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack } from "@mui/material";
import CompactTabs from "./CompactTabs";
import Iconify from "src/components/iconify";
import { ShowComponent } from "src/components/show";
import {
  getCompareBaselineTooltipTitle,
  getLoadingStateWithRespectiveStatus,
  TestRunExecutionStatus,
} from "src/sections/test-detail/common";
import { normalizeEvalResult } from "src/sections/develop-detail/DataTab/common";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import CallAnalyticsView from "./CallAnalyticsView";
import { apiMetricsOf, simulateAnalyticsProps } from "./formatters";
import { isLiveKitProvider } from "src/sections/agents/constants";
import ScoresListSection from "src/components/ScoresListSection/ScoresListSection";
import { buildVoiceCallScoreSource } from "src/components/voiceAnnotationSources";
import EvalsTabView from "src/components/traceDetail/EvalsTabView";
import EvalRollupBreakdown from "src/components/traceDetail/EvalRollupSection/EvalRollupBreakdown";
import { openFixWithFalcon } from "src/sections/falcon-ai/helpers/openFixWithFalcon";
import useObserveProjectPermissions from "src/sections/project/useObserveProjectPermissions";
import VoiceLogsView from "./VoiceLogsView";
import LoadingStateComponent from "src/components/CallLogsDetailDrawer/LoadingStateComponent";
import {
  extractCostBreakdown,
  extractLatencies,
} from "src/components/CallLogsDetailDrawer/utils";
import { getSpanAttributes } from "src/components/traceDetailDrawer/DrawerRightRenderer/getSpanData";
import ContentUnavailableChip from "src/components/traceDetailDrawer/ContentUnavailableChip";
import { knownUnavailableSides } from "src/components/traceDetailDrawer/contentUnavailable";
import AttributesTable from "./AttributesTable";
import MessagesView from "./MessagesView";
import CallDetailsBar from "./CallDetailsBar";
import ScenarioView from "./ScenarioView";
import { isEmptyPersona } from "./persona.utils";

const TABS = {
  ANALYTICS: "analytics",
  EVALUATIONS: "evaluations",
  MESSAGES: "messages",
  LOGS: "logs",
  ATTRIBUTES: "attributes",
  ANNOTATIONS: "annotations",
  SCENARIO: "scenario",
};

const hasAttributeContent = (value) => {
  if (!value) return false;
  if (Array.isArray(value)) return value.length > 0;
  if (typeof value === "object") return Object.keys(value).length > 0;
  return true;
};

const VoiceRightPanel = ({
  data,
  onCompareBaseline,
  onAction,
  hiddenActionIds = [],
  hideStatusChip = false,
  hideAnnotationTab,
  showFixWithFalcon = true,
  initialEvalFocus = false,
}) => {
  const { canEdit } = useObserveProjectPermissions();
  const [currentTab, setCurrentTab] = useState(TABS.ANALYTICS);
  const evalFocusSeededRef = useRef(false);
  useEffect(() => {
    if (!initialEvalFocus) {
      evalFocusSeededRef.current = false;
      return;
    }
    if (!evalFocusSeededRef.current) {
      evalFocusSeededRef.current = true;
      setCurrentTab(TABS.EVALUATIONS);
    }
  }, [initialEvalFocus]);
  const isSimulate = data?.module === "simulate";
  // Prefer the conversation root span (where voice-call attributes/raw_log
  // live). `trace.observation_spans.all()` is returned without a guaranteed
  // order, so [0] can be a child span with an empty span_attributes object.
  const observationSpan = useMemo(() => {
    const spans = data?.observation_span;
    if (!Array.isArray(spans) || spans.length === 0) return undefined;
    return (
      spans.find(
        (s) => !s?.parent_span_id && s?.observation_type === "conversation",
      ) ||
      spans.find((s) => !s?.parent_span_id) ||
      spans[0]
    );
  }, [data?.observation_span]);
  // Sides of the call the backend could only serve as a stored preview. Only
  // the root span's marker counts (child markers are not aggregated); the
  // call-level marker is read too for older payloads. Informational only.
  const unavailableSides = useMemo(
    () => [
      ...new Set([
        ...knownUnavailableSides(observationSpan?.content_unavailable),
        ...knownUnavailableSides(data?.content_unavailable),
      ]),
    ],
    [observationSpan, data?.content_unavailable],
  );
  // Voice detail can receive the trace-detail tree directly or its legacy
  // flattened root span. Prefer the additive rollup whenever either shape
  // supplies it; scalar eval outputs remain the compatibility fallback.
  const evalRollup = useMemo(() => {
    if (data?.eval_rollup) return data.eval_rollup;
    const tree = data?.observation_spans || data?.observation_span;
    if (!Array.isArray(tree)) return null;
    const root = tree.find(
      (entry) => entry?.eval_rollup && !entry?.observation_span?.parent_span_id,
    );
    return root?.eval_rollup || null;
  }, [data?.eval_rollup, data?.observation_span, data?.observation_spans]);
  const canCompare = isSimulate && !!onCompareBaseline && !!data?.session_id;

  const { isCallInProgress, message: loadingMessage } =
    getLoadingStateWithRespectiveStatus(
      data?.status,
      data?.simulation_call_type,
    );

  const messagesList = useMemo(() => {
    if (Array.isArray(data?.messages)) return data.messages;
    if (Array.isArray(data?.transcript)) {
      return data.transcript.map((t) => ({
        role: t.speaker_role || t.role,
        content: t.message || t.content || t.text,
        ...t,
      }));
    }
    return [];
  }, [data]);

  const vapiId = getSpanAttributes(observationSpan)?.rawLog?.id;
  const callLogs = getSpanAttributes(observationSpan)?.callLogs;
  const hasLogs = !!vapiId || !!callLogs || !!data?.id;

  // A call can have a persona with no dataset row behind it (scenario_columns
  // empty); the Scenario tab is where that persona shows, so keep it.
  const hasScenarioData =
    isSimulate &&
    ((!!data?.scenario_columns &&
      Object.keys(data.scenario_columns).length > 0) ||
      !isEmptyPersona(data?.persona_details));

  const tabs = useMemo(() => {
    // Icons match the trace drawer's SpanDetailPane TAB_CONFIG where they
    // exist ("Evals", "Log View", "Annotations") so both drawers feel like
    // the same product.
    const t = [
      {
        label: "Call Analytics",
        value: TABS.ANALYTICS,
        icon: "solar:graph-up-linear",
      },
      {
        label: "Evals",
        value: TABS.EVALUATIONS,
        icon: "solar:check-circle-linear",
      },
      {
        label: "Messages",
        value: TABS.MESSAGES,
        icon: "solar:chat-round-line-linear",
      },
    ];
    if (hasLogs) {
      t.push({
        label: "Logs",
        value: TABS.LOGS,
        icon: "solar:list-linear",
      });
    }
    t.push({
      label: "Attributes",
      value: TABS.ATTRIBUTES,
      icon: "solar:code-linear",
    });
    if (!hideAnnotationTab) {
      t.push({
        label: "Annotations",
        value: TABS.ANNOTATIONS,
        icon: "solar:pen-linear",
      });
    }

    if (hasScenarioData) {
      t.push({
        label: "Scenario",
        value: TABS.SCENARIO,
        icon: "solar:document-text-linear",
      });
    }
    return t;
  }, [hasLogs, hasScenarioData, hideAnnotationTab]);

  const analyticsProps = useMemo(() => {
    if (isSimulate) return simulateAnalyticsProps(data);
    const rawLog = getSpanAttributes(observationSpan)?.rawLog;
    // Prefer the customer-agent metrics the backend now surfaces
    // (voice_call_detail looks them up from the matching CallExecution).
    // Fall back to the provider's raw `artifact.performanceMetrics` /
    // `costBreakdown` for pure-observe traffic where no CallExecution is
    // linked.
    const customerLatencies = data?.customer_latency_metrics?.system_metrics;
    const customerCost = data?.customer_cost_breakdown;
    return {
      transcript: data?.transcript,
      latencies:
        customerLatencies ||
        extractLatencies(rawLog?.artifact?.performanceMetrics),
      analysisSummary: rawLog?.summary || data?.call_summary,
      costBreakdown:
        customerCost || extractCostBreakdown(rawLog?.costBreakdown),
      isLiveKit: isLiveKitProvider(data?.provider),
      apiMetrics: apiMetricsOf(data),
    };
  }, [isSimulate, data, observationSpan]);

  const evalRows = useMemo(() => {
    if (isSimulate) {
      return data?.eval_metrics || data?.eval_outputs || null;
    }
    return data?.eval_outputs || observationSpan?.evals_metrics || null;
  }, [isSimulate, data, observationSpan]);

  // Normalize voice eval payloads into the shape EvalsTabView expects.
  // Voice evals come in different shapes depending on module:
  //  - observe: observationSpan.evals_metrics → { id: { name, output, reason, outputType } }
  //  - simulate: data.eval_metrics → similar per-id map OR { id: { name, score, reason } }
  //  - arrays of { name, score, reason, ... }
  // The shared EvalsTabView uses a canonical 0-100 score and eval_name
  // field so the trace drawer's traffic-light bucketing kicks in.
  const servedById = useMemo(
    () =>
      new Map(
        (isSimulate && Array.isArray(data?.evaluations)
          ? data.evaluations
          : []
        ).map((one) => [String(one?.id), one]),
      ),
    [isSimulate, data],
  );
  const isPreScaledObserveOutput = !isSimulate && Boolean(data?.eval_outputs);

  const normalizedEvals = useMemo(() => {
    if (!evalRows) return [];
    // A sub-goal check is the scenario's, not an eval; simulate tags it.
    const rows = (
      Array.isArray(evalRows)
        ? evalRows.map((e, i) => [e?.id || `eval-${i}`, e])
        : Object.entries(evalRows)
    ).filter(([, e]) => e?.kind !== "sub_goal");

    return rows.map(([id, e], i) => {
      const rawValue = e?.score ?? e?.output ?? e?.value;
      const served = servedById.get(String(e?.id ?? id));
      let score = null;
      let scoreLabel;
      let scoreItems;

      if (typeof rawValue === "number") {
        // Observe `eval_outputs` is pre-scaled to 0..100 by the backend;
        // do not re-multiply values <= 1 by 100.
        score = isPreScaledObserveOutput
          ? Math.round(rawValue * 100) / 100
          : rawValue <= 1
            ? Math.round(rawValue * 100)
            : Math.round(rawValue);
      } else if (typeof rawValue === "boolean") {
        score = rawValue ? 100 : 0;
        scoreLabel = rawValue ? "Pass" : "Fail";
      } else if (typeof rawValue === "string") {
        const lower = rawValue.toLowerCase();
        if (lower.includes("pass") || lower === "true") {
          score = 100;
          scoreLabel = "Pass";
        } else if (lower.includes("fail") || lower === "false") {
          score = 0;
          scoreLabel = "Fail";
        } else {
          // Surface the string verbatim; leave score null so the badge goes gray
          scoreLabel =
            rawValue.length > 24 ? `${rawValue.slice(0, 24)}…` : rawValue;
        }
      } else if (rawValue && typeof rawValue === "object") {
        const result = normalizeEvalResult(rawValue, e?.type || e?.output_type);
        if (result?.kind === "choices" && Array.isArray(result.items)) {
          scoreItems = result.items;
          if (typeof result.score === "number") {
            score =
              result.score <= 1
                ? Math.round(result.score * 100)
                : Math.round(result.score);
          }
        } else if (
          result?.kind === "score" &&
          typeof result.score === "number"
        ) {
          score =
            result.score <= 1
              ? Math.round(result.score * 100)
              : Math.round(result.score);
        }
      }

      return {
        id: `eval-${id}-${i}`,
        eval_name: e?.name || e?.metric || String(id),
        score,
        score_label: scoreLabel,
        score_items: scoreItems,
        passed: served?.passed,
        required: served?.required,
        optional: served?.optional,
        passThreshold: served?.pass_threshold,
        explanation: e?.reason || e?.explanation || e?.skipped_reason,
        error: e?.error === true,
        skipped: e?.skipped === true || e?.status === "skipped",
        removed: e?.removed === true,
        // Lifecycle status (pending/running/skipped) so EvalsTabView renders a
        // loading / queued / skipped state for not-yet-completed voice evals.
        status: e?.status,
        skipped_reason: e?.skipped_reason,
        // Error localization fields — pulled from whatever key the
        // backend used. Makes the shared EvalsTabView render the
        // dropdown / "Run" UX for failed voice evals.
        cell_id: e?.cell_id || e?.cellId,
        eval_config_id: e?.id || String(id),
        custom_eval_config_id: e?.custom_eval_config_id,
        observation_span_id: e?.observation_span_id,
        project_version_id: e?.project_version_id,
        template_type: e?.template_type,
        error_localizer: e?.error_localizer === true,
        error_analysis:
          e?.error_analysis || e?.errorAnalysis || e?.error_details,
        error_localizer_status:
          e?.error_localizer_status || e?.errorLocalizerStatus,
        error_localizer_message:
          e?.error_localizer_message || e?.errorLocalizerMessage,
        selected_input_key: e?.selected_input_key || e?.selectedInputKey,
        datapoint: e?.datapoint || {
          selectedInputKey: e?.selected_input_key || e?.selectedInputKey,
          selected_input_key: e?.selected_input_key || e?.selectedInputKey,
          inputData: e?.input_data || e?.inputData,
          input_data: e?.input_data || e?.inputData,
          inputTypes: e?.input_types || e?.inputTypes,
          input_types: e?.input_types || e?.inputTypes,
        },
      };
    });
  }, [evalRows, servedById, isPreScaledObserveOutput]);

  const traceId = data?.trace_id || data?.id;
  const annotationSources = useMemo(() => {
    // observationSpan is already computed above: finds root by parent_span_id === null
    // and observation_type === "conversation", so use it directly instead of [0].
    return buildVoiceCallScoreSource({
      traceId,
      rootSpanId: observationSpan?.id,
      isSimulate,
      callExecutionId: data?.id,
    });
  }, [isSimulate, data?.id, traceId, observationSpan?.id]);

  const attributesObj = useMemo(() => {
    // Source-of-truth chain, in order of richness:
    //  1. Root observation span's attributes — observability-on path.
    //  2. `data.attributes` — simulate detail endpoint's flattened dict
    //     built from `provider_call_data` via the same extractor the
    //     ingest pipeline uses, so the observability-off drawer mirrors
    //     the observe shape (~40 flat keys vs. a single raw_log tree).
    //  3. Legacy `trace_details.attributes` for older cached payloads.
    //  4. The span object itself as a last resort.
    return (
      [
        observationSpan?.span_attributes,
        data?.attributes,
        data?.trace_details?.attributes,
        observationSpan,
      ].find(hasAttributeContent) || null
    );
  }, [data, observationSpan]);

  return (
    <Stack
      sx={{
        minHeight: 300,
        height: "100%",
        containerType: "inline-size",
        display: "flex",
        flexDirection: "column",
        overflow: "hidden",
      }}
    >
      {/* Call details — chips + tags + Actions button live at the top of
          the right panel, matching the trace drawer's span-detail-pane
          layout. */}
      <CallDetailsBar
        data={data}
        onAction={onAction}
        hiddenActionIds={hiddenActionIds}
        hideStatusChip={hideStatusChip}
      />

      {unavailableSides.length > 0 && (
        <Box sx={{ flexShrink: 0, px: 1.25, pb: 0.5 }}>
          <ContentUnavailableChip sides={unavailableSides} subject="call" />
        </Box>
      )}

      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        gap={1}
        sx={{
          flexShrink: 0,
          px: 1.25,
          minWidth: 0,
        }}
      >
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <CompactTabs
            value={currentTab}
            onChange={(_, value) => setCurrentTab(value)}
            tabs={tabs}
          />
        </Box>
        {canCompare && (
          <CustomTooltip
            show={data?.status !== TestRunExecutionStatus.COMPLETED}
            title={getCompareBaselineTooltipTitle(data?.status)}
            type="black"
            arrow
            placement="bottom"
            size="small"
          >
            <span>
              <Button
                variant="outlined"
                color="primary"
                size="small"
                disabled={data?.status !== TestRunExecutionStatus.COMPLETED}
                startIcon={
                  <Iconify icon="solar:transfer-horizontal-linear" width={13} />
                }
                onClick={() => onCompareBaseline(true)}
                sx={{
                  whiteSpace: "nowrap",
                }}
              >
                Compare with baseline
              </Button>
            </span>
          </CustomTooltip>
        )}
      </Stack>

      <ShowComponent condition={isCallInProgress}>
        <LoadingStateComponent message={loadingMessage} />
      </ShowComponent>

      <ShowComponent condition={!isCallInProgress}>
        <Box
          sx={{
            flex: 1,
            minHeight: 0,
            width: "100%",
            overflow: "auto",
            px: 1.25,
            py: 1,
          }}
        >
          <ShowComponent condition={currentTab === TABS.ANALYTICS}>
            <CallAnalyticsView {...analyticsProps} />
          </ShowComponent>

          <ShowComponent condition={currentTab === TABS.EVALUATIONS}>
            {evalRollup && <EvalRollupBreakdown rollup={evalRollup} />}
            <EvalsTabView
              evals={normalizedEvals}
              emptyMessage="No evaluations for this call"
              showSpanColumn={false}
              // A host with no Falcon flow wired (environment runs) turns it off.
              showFixWithFalcon={showFixWithFalcon}
              onFixWithFalcon={({ level, ev, failingEvals, allEvals }) => {
                const projectId = data?.project_id;
                const callId = data?.id;
                if (level === "eval" && ev) {
                  openFixWithFalcon({
                    level: "eval",
                    context: {
                      trace_id: traceId,
                      call_id: callId,
                      span_id: ev.spanId || ev.observation_span_id,
                      eval_log_id: ev.eval_log_id || ev.cell_id || ev.log_id,
                      custom_eval_config_id:
                        ev.custom_eval_config_id || ev.eval_config_id,
                      eval_name: ev.eval_name,
                      score: ev.score,
                      explanation: ev.explanation || ev.eval_explanation,
                      project_id: projectId,
                      module: data?.module,
                    },
                  });
                  return;
                }
                const total = (allEvals || []).length;
                const passCount = (allEvals || []).filter(
                  (e) => e.score != null && e.score >= 50,
                ).length;
                openFixWithFalcon({
                  level: "voice",
                  context: {
                    trace_id: traceId,
                    call_id: callId,
                    project_id: projectId,
                    module: data?.module,
                    evals_summary: `${passCount}/${total} passed`,
                    failing_evals: (failingEvals || []).map((e) => ({
                      name: e.eval_name,
                      score: e.score,
                    })),
                  },
                });
              }}
            />
          </ShowComponent>

          <ShowComponent condition={currentTab === TABS.MESSAGES}>
            <MessagesView messages={messagesList} />
          </ShowComponent>

          <ShowComponent condition={currentTab === TABS.LOGS && hasLogs}>
            <VoiceLogsView
              module={data?.module}
              callLogId={data?.id}
              vapiId={vapiId}
              callLogs={callLogs}
            />
          </ShowComponent>

          <ShowComponent condition={currentTab === TABS.ATTRIBUTES}>
            <AttributesTable attributes={attributesObj} />
          </ShowComponent>

          <ShowComponent condition={currentTab === TABS.ANNOTATIONS}>
            <ScoresListSection
              sourceType={annotationSources.sourceType}
              sourceId={annotationSources.sourceId}
              secondarySourceType={annotationSources.secondarySourceType}
              secondarySourceId={annotationSources.secondarySourceId}
              projectId={data?.project_id}
              openQueueItemOnRowClick={!isSimulate}
              title=""
              renderActions={
                onAction && canEdit ? (
                  <Button
                    size="small"
                    variant="outlined"
                    startIcon={<Iconify icon="solar:add-linear" width={13} />}
                    onClick={() => onAction("annotate")}
                    sx={{
                      borderColor: "divider",
                      color: "text.primary",
                    }}
                  >
                    Add Label
                  </Button>
                ) : null
              }
            />
          </ShowComponent>

          <ShowComponent
            condition={currentTab === TABS.SCENARIO && hasScenarioData}
          >
            <ScenarioView data={data} />
          </ShowComponent>
        </Box>
      </ShowComponent>
    </Stack>
  );
};

VoiceRightPanel.propTypes = {
  data: PropTypes.object.isRequired,
  onCompareBaseline: PropTypes.func,
  onAction: PropTypes.func,
  hiddenActionIds: PropTypes.arrayOf(PropTypes.string),
  hideStatusChip: PropTypes.bool,
  hideAnnotationTab: PropTypes.bool,
  showFixWithFalcon: PropTypes.bool,
  initialEvalFocus: PropTypes.bool,
};

export default VoiceRightPanel;

import React, { useCallback, useMemo, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Paper from "@mui/material/Paper";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import { useNavigate } from "react-router-dom";

import { paths } from "src/routes/paths";

import {
  GatewayEmptyState,
  GatewayFilterBar,
  GatewayGrid,
} from "../../components/frame";
import { migrateColumnState } from "../../components/frame/column-state";
import useCardLayout from "../../components/useCardLayout";
import StackedCardsSkeleton from "../../components/StackedCardsSkeleton";
import SegmentedFilter from "../../components/SegmentedFilter";
import GatewayAdminOnly from "../../components/GatewayAdminOnly";
import InfoTip from "../../components/InfoTip";
import { useGatewayAdmin } from "../../hooks/useGatewayAdmin";
import { isStoredChecksMap } from "../../hooks/useConfigPatch";
import { useGatewayConfig } from "../../providers/hooks/useGatewayConfig";
import { useOrgConfig } from "../../providers/hooks/useOrgConfig";
import { catalogEntry, isShownCheck } from "../catalog";
import {
  normalizeGuardrails,
  readableRuleId,
  ruleRows,
} from "../catalog/rule-model";
import { useGuardrailKpis } from "../hooks/useGuardrailKpis";
import { useGuardrailFeedbackSummary } from "../hooks/useGuardrailFeedback";
import { useRuleActions } from "../hooks/useRuleActions";
import { exampleForCheck } from "../test/examples";
import RuleCards from "./RuleCards";
import AddCheckDialog from "./AddCheckDialog";
import PipelineSettings, { NodePipelineNote } from "./PipelineSettings";
import RuleDrawer from "./RuleDrawer";
import StoredRuleDrawer from "./StoredRuleDrawer";
import { STORED_ONLY_CHECKS } from "../../constants/storedOnlyChecks";
import {
  storedCheckEntry,
  storedCheckOn,
  storedCheckThreshold,
} from "../catalog/storedCheckSummary";
import StatStrip from "./StatStrip";
import { ROW_ACTION, ruleColumns } from "./rule-columns";
import {
  NOT_ENFORCED_STATUS,
  guardrailsAreOff,
} from "../../utils/guardrailPipeline";

const STATUS_FILTERS = [
  { value: "all", label: "All rules" },
  { value: "on", label: "On" },
  { value: "off", label: "Off" },
];

// The user's column order, visibility and sort, kept in this browser. A
// layout saved before the columns were narrowed and On/Status pinned right
// is carried over without its widths and pin, so the new ones apply and
// the switch stays on screen.
const LAYOUT_KEY = "gateway-guardrail-rules-v2";
const OLD_LAYOUT_KEY = "gateway-guardrail-rules";
const DROPPED_KEYS = new Set(["width", "flex", "pinned"]);
const carriedLayout = (state) =>
  state
    .filter((col) => col && typeof col === "object")
    .map((col) =>
      Object.fromEntries(
        Object.entries(col).filter(([key]) => !DROPPED_KEYS.has(key)),
      ),
    );

// A check the catalog does not know is stored under an id such as
// "secrets-detection". Its row, card, drawer and messages read it as words
// (readableRuleId, the same helper the Logs and Analytics tabs name rules
// with, so one rule has one name). The id itself stays behind Copy reference.
function readableLabel(row) {
  return row.label === row.id ? readableRuleId(row.label) : row.label;
}

// The last 7 days, fixed for the life of the page so the query key is stable.
function useLastWeek() {
  return useMemo(() => {
    const end = new Date();
    end.setSeconds(0, 0);
    const start = new Date(end.getTime() - 7 * 24 * 3600 * 1000);
    return { start: start.toISOString(), end: end.toISOString() };
  }, []);
}

// Said when any rule reads the model's answer: one line on the page, and in
// its tooltip which answers those checks read and what a block does to a
// stream.
const AFTER_LLM_SHORT =
  "After LLM checks read the model's answer; a stream they can block starts once it passes.";
const AFTER_LLM_NOTE =
  "After LLM checks read the text of the model's answer, not the prompt, on chat, completions, Anthropic Messages, Gemini and Responses requests, streamed or not. Other APIs' output (transcriptions, OCR, Assistants, Realtime) is not read. A stream that an After LLM check in block mode reads is held until the check passes, so its answer starts once it is complete; a blocked stream carries none of the answer and ends with the guardrail's error. A background Responses request is refused when an After LLM check would block it, as its answer never reaches the gateway.";

/**
 * The org's guardrail rules: a 7-day strip, one grid (sortable, resizable,
 * remembered per browser), a drawer per rule, the catalog to add a check, and
 * the section-wide pipeline settings. Every write goes through
 * useRuleActions and reports whether the gateway has the change; only an
 * Owner or Admin may make one (useGatewayAdmin), and for anyone else each
 * write control shows disabled and says why.
 */
export default function RulesView({ gatewayId }) {
  // Before the grid reads its saved layout (on grid ready).
  useState(() => migrateColumnState(OLD_LAYOUT_KEY, LAYOUT_KEY, carriedLayout));
  const navigate = useNavigate();
  const stacked = useCardLayout();
  const orgConfig = useOrgConfig();
  const saved = orgConfig.data?.guardrails;
  const asMap = isStoredChecksMap(saved);
  const { canEdit } = useGatewayAdmin();
  const gatewayConfig = useGatewayConfig(gatewayId);
  // 850(a): stored rules remain editable while the node pipeline is off.
  // Keep stored enabled state distinct from current enforcement.
  const off = guardrailsAreOff(gatewayConfig);
  const week = useLastWeek();
  // The strip's totals, read as the Analytics tab reads them (its 7-day
  // range charts day buckets).
  const kpis = useGuardrailKpis({ ...week, granularity: "day" });
  const { overview, rules: ruleStats } = kpis;
  const feedback = useGuardrailFeedbackSummary();
  const actions = useRuleActions({
    gatewayId,
    saved,
    orgConfig: orgConfig.data,
  });

  const [search, setSearch] = useState("");
  const [status, setStatus] = useState("all");
  const [picking, setPicking] = useState(false);
  // {row} for an existing rule, {meta} for a new one from the catalog.
  const [open, setOpen] = useState(null);

  const ruleStatsState = ruleStats.isError
    ? "error"
    : ruleStats.isLoading
      ? "loading"
      : "ready";
  const feedbackState = feedback.isError
    ? "error"
    : feedback.isLoading
      ? "loading"
      : "ready";

  // A partner check is listed only once its account is configured
  // (isShownCheck); one stored without it stays stored, unlisted.
  const rows = useMemo(
    () =>
      ruleRows(normalizeGuardrails(saved || {}), {
        ruleStats: ruleStats.data,
        feedback: feedback.data,
        asMap,
        ruleStatsState,
        feedbackState,
      })
        .map((row) =>
          STORED_ONLY_CHECKS.has(row.id)
            ? {
                ...row,
                storedOnly: true,
                check: storedCheckEntry(saved, row.id),
                enabled: storedCheckOn(saved, row.id),
                threshold: storedCheckThreshold(saved, row.id),
                needsSetup: false,
              }
            : row,
        )
        .filter((row) => isShownCheck(catalogEntry(row.id), row.check))
        .map((row) => ({ ...row, label: readableLabel(row) })),
    [saved, asMap, ruleStats.data, feedback.data, ruleStatsState, feedbackState],
  );

  const shown = useMemo(() => {
    const query = search.trim().toLowerCase();
    return rows.filter(
      (row) =>
        (status === "all" || (status === "on") === row.enabled) &&
        (!query ||
          `${row.label} ${row.ruleName} ${row.description}`
            .toLowerCase()
            .includes(query)),
    );
  }, [rows, search, status]);

  const openRow = useCallback(
    (row) => setOpen({ row, meta: catalogEntry(row.id) }),
    [],
  );

  // The open drawer keeps the row it was opened with (its form, save and
  // remove stay bound to that session), but its 7-day stats are the open
  // rule's current row, found by id in every rule (not only the filtered
  // ones), so a read that fails or a retry that lands while it is open
  // shows there. A rule no longer listed keeps the row it opened with.
  const openId = open?.row?.id;
  const openActivity = openId
    ? rows.find((row) => row.id === openId) || open.row
    : null;

  const columns = useMemo(
    () =>
      ruleColumns({
        onToggle: (row, enabled) =>
          actions.toggleRule(row, enabled).catch(() => {}),
        onSetUp: openRow,
        busy: actions.isSaving,
        canEdit,
        enforced: !off,
      }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [actions.isSaving, actions.toggleRule, openRow, canEdit, off],
  );

  const configured = useMemo(() => new Set(rows.map((row) => row.id)), [rows]);
  const active = rows.filter((row) => row.enabled && !row.needsSetup).length;
  const readsAnswer = rows.some((row) => row.stage === "response");

  const operatorGuardrails = useMemo(() => {
    const fromPipeline = gatewayConfig.data?.guardrail_pipeline?.operator_checks;
    const fromGateway = gatewayConfig.data?.gateway?.operator_guardrails;
    const list = Array.isArray(fromPipeline)
      ? fromPipeline
      : Array.isArray(fromGateway)
        ? fromGateway
        : [];
    return list.filter((c) => c && c.enabled !== false);
  }, [gatewayConfig.data]);

  if (orgConfig.isError) {
    return (
      <GatewayEmptyState
        icon="guardrails"
        title="Guardrails could not be loaded"
        description="The organization's gateway config did not load, so its rules are not shown. Nothing has changed."
        actionLabel="Try again"
        onAction={() => orgConfig.refetch()}
      />
    );
  }

  const saveTarget = async (target, form, { tryAfterSave = false } = {}) => {
    const checkName = target.row?.id || target.meta.name;
    const result = await actions.saveRule({
      catalogName: checkName,
      meta: target.meta,
      check: target.row?.check || null,
      label: target.row?.label || target.meta?.label,
      form,
    });
    if (!tryAfterSave) return result;
    // The shared hook rejects a stored-but-not-applied save. A missing receipt
    // (including a no-op) is not positive evidence either; keep the form open.
    if (result?.gateway_synced !== true) {
      throw new Error(
        "Gateway apply was not confirmed. Your changes may be stored, but this view cannot confirm that requests use this check. Review the rule before testing.",
        { cause: "gateway_apply_unconfirmed" },
      );
    }
    if (canEdit && !off && gatewayId && exampleForCheck(checkName)) {
      navigate(paths.dashboard.gateway.guardrails.playground, {
        state: { guardrailTest: { gatewayId, checkName } },
      });
    }
    return result;
  };

  const save = (form, intent) => saveTarget(open, form, intent);

  const isEmpty =
    !orgConfig.isLoading &&
    rows.length === 0 &&
    operatorGuardrails.length === 0;
  const clearFilters = () => {
    setSearch("");
    setStatus("all");
  };

  return (
    <>
      {/* With no rule there is nothing to count: the empty state stands
          alone instead of under a strip of zeros. */}
      {!isEmpty && (
        <StatStrip
          label="Last 7 days"
          loading={orgConfig.isLoading || overview.isLoading}
          items={[
            off
              ? {
                  label: "Active rules",
                  value: NOT_ENFORCED_STATUS,
                  detail: `${rows.length} saved`,
                }
              : { label: "Active rules", value: `${active} of ${rows.length}` },
            ...kpis.items,
          ]}
        />
      )}

      {isEmpty ? (
        <>
          <GatewayEmptyState
            icon="guardrails"
            title="No guardrails"
            description={
              off
                ? "No check is set up for this organization."
                : canEdit
                  ? "Add a check to scan requests for personal data, secrets or prompt injection before they reach a model."
                  : "An Owner or Admin can add a check to scan requests for personal data, secrets or prompt injection before they reach a model."
            }
            actionLabel={canEdit ? "Add check" : undefined}
            onAction={canEdit ? () => setPicking(true) : undefined}
          />
          {/* With no checks, how they would run, read-only. */}
          <NodePipelineNote
            nodePipeline={gatewayConfig.data?.guardrail_pipeline}
            guardrails={saved}
          />
        </>
      ) : (
        <>
          <GatewayFilterBar
            search={search}
            onSearchChange={setSearch}
            searchPlaceholder="Search rules"
            actions={
              <GatewayAdminOnly allowed={canEdit}>
                <Button
                  variant="contained"
                  color="primary"
                  disabled={!canEdit}
                  onClick={() => setPicking(true)}
                >
                  Add check
                </Button>
              </GatewayAdminOnly>
            }
          >
            <SegmentedFilter
              aria-label="Status"
              options={STATUS_FILTERS}
              value={status}
              onChange={setStatus}
            />
          </GatewayFilterBar>
          {stacked && orgConfig.isLoading ? (
            <StackedCardsSkeleton />
          ) : stacked && !orgConfig.isLoading && shown.length > 0 ? (
            <RuleCards
              rows={shown}
              onOpen={openRow}
              StatusControl={
                columns.find((c) => c.colId === "status")?.cellRenderer
              }
            />
          ) : (
            <GatewayGrid
              rowData={orgConfig.isLoading ? undefined : shown}
              loading={orgConfig.isLoading}
              columnDefs={columns}
              stateKey={LAYOUT_KEY}
              getRowId={(params) => params.data.id}
              height="auto"
              domLayout="autoHeight"
              onRowClicked={(event) => {
                if (event.event?.target?.closest?.(`[${ROW_ACTION}]`)) return;
                openRow(event.data);
              }}
              rowStyle={{ cursor: "pointer" }}
              emptyState={{
                variant: "no-results",
                title: "No rule matches",
                onAction: clearFilters,
              }}
            />
          )}
          {readsAnswer && (
            <Box
              data-testid="after-llm-note"
              sx={{ display: "flex", alignItems: "center", gap: 0.5 }}
            >
              <Typography typography="s2" color="text.secondary">
                {AFTER_LLM_SHORT}
              </Typography>
              <InfoTip
                title={AFTER_LLM_NOTE}
                label="What After LLM checks read"
              />
            </Box>
          )}
          {!orgConfig.isLoading && (
            <PipelineSettings
              guardrails={saved}
              busy={actions.isSaving}
              canEdit={canEdit}
              nodePipeline={gatewayConfig.data?.guardrail_pipeline}
              onSaveTimeout={(ms) => actions.saveTimeout(ms).catch(() => {})}
            />
          )}
        </>
      )}

      <AddCheckDialog
        open={picking}
        configured={configured}
        asMap={asMap}
        canEdit={canEdit}
        enforced={!off}
        allowTry={Boolean(gatewayId)}
        onClose={() => setPicking(false)}
        onPick={(meta) => {
          setPicking(false);
          setOpen({ row: null, meta });
        }}
        onSave={(meta, form, intent) =>
          saveTarget({ row: null, meta }, form, intent)
        }
      />
      <StoredRuleDrawer
        open={Boolean(open?.row?.storedOnly)}
        row={open?.row}
        meta={open?.meta}
        canEdit={canEdit}
        enforced={!off}
        onClose={() => setOpen(null)}
        onTurnOff={() => actions.toggleRule(open.row, false)}
        onRemove={() => actions.removeRule(open.row)}
      />
      {operatorGuardrails.length > 0 && (
        <Paper
          variant="outlined"
          sx={{ mt: 2, p: 2 }}
          data-testid="operator-guardrails-section"
        >
          <Typography variant="subtitle2">
            Set by the gateway operator
          </Typography>
          <Typography variant="caption" color="text.secondary" sx={{ display: "block", mb: 1.5 }}>
            Enforced at the gateway node level (read-only).
          </Typography>
          <Stack spacing={1}>
            {operatorGuardrails.map((check) => (
              <Box
                key={`${check.name}-${check.stage || "pre"}`}
                sx={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: 1.5,
                  py: 0.75,
                  px: 1.25,
                  borderRadius: 1,
                  border: "1px solid",
                  borderColor: "divider",
                }}
              >
                <Box sx={{ minWidth: 0 }}>
                  <Typography variant="body2" fontWeight={500} noWrap>
                    {check.name}
                  </Typography>
                  <Typography variant="caption" color="text.secondary">
                    Stage: {check.stage || "pre"} · Action: {check.action || "block"}
                  </Typography>
                </Box>
                <Chip
                  size="small"
                  variant="outlined"
                  color="info"
                  label="Operator-managed"
                />
              </Box>
            ))}
          </Stack>
        </Paper>
      )}

      <RuleDrawer
        open={Boolean(open) && !open?.row?.storedOnly}
        meta={open?.meta || null}
        row={open?.row || null}
        activity={openActivity}
        asMap={asMap}
        canEdit={canEdit}
        canRemove={open?.row ? actions.canRemoveRow(open.row) : actions.canRemoveRule}
        enforced={!off}
        onClose={() => setOpen(null)}
        allowTry={Boolean(gatewayId)}
        onSave={save}
        onRemove={open?.row ? () => actions.removeRule(open.row) : undefined}
        onRetryStats={() => {
          ruleStats.refetch();
          feedback.refetch();
        }}
      />
    </>
  );
}

RulesView.propTypes = {
  gatewayId: PropTypes.string,
};

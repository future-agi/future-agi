import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { countBy, groupBy } from "lodash";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { useQuery } from "@tanstack/react-query";
import { useNavigate, useSearchParams } from "react-router-dom";

import axios, { endpoints } from "src/utils/axios";
import { paths } from "src/routes/paths";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { ROW_HEIGHT } from "src/theme/sizes";

import {
  GatewayEmptyState,
  GatewayFilterBar,
  GatewayGrid,
  GatewayStatusChip,
} from "../../components/frame";
import TriggeredRequestCards from "./TriggeredRequestCards";
import { RuleIdentityCell } from "./RuleIdentity";
import useCardLayout from "../../components/useCardLayout";
import StackedCardsSkeleton from "../../components/StackedCardsSkeleton";
import EventTime from "../../components/EventTime";
import SegmentedFilter from "../../components/SegmentedFilter";
import { catalogEntry, KIND_LABELS } from "../catalog";
import { ruleLabel, RULE_TO_CATALOG } from "../catalog/rule-model";
import { FILTER_SELECT } from "../rules/filter-select";
import { formatEventTime } from "../../utils/eventTime";
import { EMPTY } from "../../utils/formatters";
import { apiKeyLabel } from "../../utils/explorerLabels";
import { statusRole } from "./statusRole";

const LIMIT = 100;

// metadata.guardrail_action, as the gateway writes it (guardrails/plugin.go).
// A request a check blocked, on the request or on the model's answer, is
// recorded with its 403.
export const ACTIONS = {
  blocked: { tone: "error", label: "Blocked" },
  redacted: { tone: "neutral", label: "Redacted" },
  warned: { tone: "warning", label: "Warned" },
  logged: { tone: "neutral", label: "Logged" },
};

// What a check did in guardrail_results -> the request's action.
const CHECK_ACTIONS = [
  ["block", "blocked"],
  ["redacted", "redacted"],
  ["warn", "warned"],
  ["log", "logged"],
];

// A check that rewrote the text says so in its outcome. Its action alone does
// not: a check set to redact can have left the text as it was.
const checkDid = (check) =>
  check?.outcome === "redacted" ? "redacted" : check?.action;

/**
 * What the request's checks did: the action the gateway recorded, else the
 * strongest action of the checks stored with it (block, redact, warn, log).
 */
export function displayAction(action, results) {
  const taken = new Set(storedChecks(results).map(checkDid));
  // An earlier gateway recorded a request it redacted as logged or warned;
  // the check's stored outcome says what happened.
  if (taken.has("redacted") && ["logged", "warned"].includes(action)) {
    return "redacted";
  }
  if (action) return action;
  return CHECK_ACTIONS.find(([check]) => taken.has(check))?.[1] || "";
}

const BLOCK_PREFIX = /^Request blocked by guardrail:\s*[^—]+?\s*—\s*/;
// A block message with no "— <why>" part names only the rule, which the Rule
// and Action columns already show: it is not a reason.
const BARE_BLOCK = /^Request blocked by guardrail:[^—]*$/;

// The checks the gateway stored for a request (an object with `checks`, a
// bare list, or either as JSON text, as the request drawer reads them).
function storedChecks(raw) {
  let value = raw;
  if (typeof value === "string") {
    try {
      value = JSON.parse(value);
    } catch {
      return [];
    }
  }
  if (Array.isArray(value)) return value;
  return Array.isArray(value?.checks) ? value.checks : [];
}

const checkText = (check) => check?.message || check?.details || check?.reason;

// The checks' actions whose message is the reason ("mask" is the earlier
// name of a check that rewrites the text).
const ACTING = new Set(["block", "redact", "mask", "warn"]);

// The messages of the checks stored with a request: those that blocked,
// redacted or warned, else those that logged or matched (a logged request's
// checks).
function storedReason(raw) {
  const checks = storedChecks(raw);
  const said = (list) =>
    list
      .map(checkText)
      .filter((text) => typeof text === "string" && text !== "")
      .join("; ");
  const acting = said(
    checks.filter((c) => ACTING.has(c?.action) || c?.outcome === "redacted"),
  );
  if (acting) return acting;
  return said(
    checks.filter(
      (c) => c?.action === "log" || (!c?.action && c?.triggered === true),
    ),
  );
}

// Why the rule matched: the block message without its prefix, or the
// warnings the gateway recorded ("<rule>: <message>"), or, for a block on
// the answer (recorded with a 2xx, no error message) or a redacted or logged
// request, the checks' messages in guardrail_results.
export function matchReason(log) {
  const meta = log?.metadata || {};
  const action = displayAction(meta.guardrail_action, log?.guardrail_results);
  if (action === "redacted") {
    const stored = storedReason(log?.guardrail_results);
    if (stored) return stored;
  }
  // A request the checks let through can still fail for another reason: that
  // error does not say why the rule matched.
  const letThrough = ["redacted", "warned", "logged"].includes(action);
  if (
    !letThrough &&
    log?.error_message &&
    !BARE_BLOCK.test(log.error_message)
  ) {
    return log.error_message.replace(BLOCK_PREFIX, "");
  }
  if (meta.guardrail_warnings) {
    return meta.guardrail_warnings
      .split("; ")
      .map((warning) => warning.replace(/^[^:]+:\s*/, ""))
      .join("; ");
  }
  return storedReason(log?.guardrail_results);
}

/** A Why cell: the reason, or the one empty mark. */
export const reasonText = (reason) => reason || EMPTY;

// The grid's Why cell when the gateway recorded no reason: said in words,
// muted, rather than a bare dash beside the other columns.
const NO_REASON = "No reason recorded";

// The rule a request matched: the name the gateway recorded, else the names
// of the checks stored with it, else nothing (shown as "Rule not recorded").
export function matchedRule(log) {
  const named = log?.metadata?.guardrail_name;
  if (named) return named;
  const names = storedChecks(log?.guardrail_results)
    .map((check) => check?.name || check?.check_name)
    .filter((name) => typeof name === "string" && name !== "");
  return [...new Set(names)].join(",");
}

export const NO_RULE = "Rule not recorded";

// A request the list holds as matched, unless the log itself says it matched
// nothing (a list that ignored the filter): those are not counted or listed,
// so the header and the rows tell one story.
function matchedLog(log) {
  if (log?.guardrail_triggered !== false) return true;
  return Boolean(
    matchedRule(log) ||
      displayAction(log?.metadata?.guardrail_action, log?.guardrail_results),
  );
}

// The header: how many requests matched a rule, how many of them are loaded
// when the list holds more, and "N of M" when a filter narrows the rows.
function matchedCountText(count, loaded, shown) {
  const filtered = shown < loaded;
  if (count > loaded) {
    const recent = `${loaded} most recent of ${count} requests that matched a rule`;
    return filtered ? `${shown} of the ${recent}` : `The ${recent}`;
  }
  if (filtered) return `${shown} of ${count} requests that matched a rule`;
  return `${count} ${count === 1 ? "request" : "requests"} matched a rule`;
}

const ruleIds = (row) => row.rule.split(",").filter(Boolean);

// Same-name rules stay separate. Use the catalog kind first; number rules
// within a kind only when the recorded IDs are our only way to tell them apart.
function ruleFilterOptions(ids) {
  return Object.entries(groupBy(ids, ruleLabel))
    .sort(([a], [b]) => a.localeCompare(b))
    .flatMap(([name, group]) => {
      if (group.length === 1) return [{ id: group[0], label: name }];
      const withKind = group
        .sort((a, b) => a.localeCompare(b))
        .map((id) => ({
          id,
          kind: catalogEntry(RULE_TO_CATALOG[id] || id)?.kind || "custom",
        }));
      const counts = countBy(withKind, "kind");
      const seen = {};
      return withKind.map(({ id, kind }) => {
        seen[kind] = (seen[kind] || 0) + 1;
        const ordinal = counts[kind] > 1 ? ` ${seen[kind]}` : "";
        return { id, label: `${name} (${KIND_LABELS[kind]}${ordinal})` };
      });
    });
}

function toRow(log) {
  const meta = log.metadata || {};
  const rule = matchedRule(log);
  return {
    id: log.id,
    requestId: log.request_id || log.id,
    time: log.started_at,
    rule,
    ruleLabel:
      rule.split(",").filter(Boolean).map(ruleLabel).join(", ") || NO_RULE,
    action: displayAction(meta.guardrail_action, log.guardrail_results),
    statusCode: log.status_code,
    model: log.model || "",
    key: apiKeyLabel(meta.auth_key_name) || "",
    reason: matchReason(log),
  };
}

const ACTION_OPTIONS = [
  { value: "all", label: "All actions" },
  ...Object.entries(ACTIONS).map(([value, { label }]) => ({ value, label })),
];

const fixed = (width) => ({ width, minWidth: width, flex: 0 });

const COPY_RULE_CONTROL = "[data-copy-rule-id]";

// AG Grid normally tabs directly to the next cell. Visit this cell's copy
// button once on the way through and let the button handle Enter and Space.
function ruleCopyKeyboardEvent({ event }) {
  const control = event.target.closest(COPY_RULE_CONTROL);
  if (event.key === "Enter" || event.key === " ") return Boolean(control);
  if (event.key !== "Tab") return false;
  const cell = event.target.closest('[role="gridcell"]');
  const next = event.shiftKey
    ? control && cell
    : !control && cell?.querySelector(COPY_RULE_CONTROL);
  if (!next) return false;
  event.preventDefault();
  next.focus();
  return true;
}

const COLUMNS = [
  {
    field: "time",
    headerName: "Time",
    valueFormatter: ({ value }) => formatEventTime(value),
    cellRenderer: ({ value }) => <EventTime value={value} />,
    sort: "desc",
    ...fixed(180),
  },
  // colId stays "rule" so a column layout saved before keeps applying. The
  // recorded ID is available in the tooltip and through the copy control.
  {
    colId: "rule",
    field: "ruleLabel",
    headerName: "Rule",
    cellRenderer: RuleIdentityCell,
    suppressKeyboardEvent: ruleCopyKeyboardEvent,
    tooltipValueGetter: ({ data }) => {
      const ids = data?.rule ? data.rule.split(",").filter(Boolean) : [];
      if (!ids.length) return undefined;
      return `${ids.length > 1 ? "Rule ids" : "Rule id"}: ${ids.join(", ")}`;
    },
    ...fixed(190),
  },
  {
    field: "action",
    headerName: "Action",
    cellRenderer: ({ value }) =>
      ACTIONS[value] ? (
        <GatewayStatusChip
          tone={ACTIONS[value].tone}
          label={ACTIONS[value].label}
          showIcon={false}
        />
      ) : (
        value || EMPTY
      ),
    ...fixed(180),
  },
  {
    field: "statusCode",
    headerName: "Status",
    // The text export and copy read; the cell shows the code coloured by
    // its HTTP class (statusRole), with the same dash when there is none.
    valueFormatter: ({ value }) => (value ? String(value) : EMPTY),
    cellRenderer: ({ value }) => (
      <StatusBadge
        status={value || EMPTY}
        label={String(value || EMPTY)}
        role={statusRole(value)}
      />
    ),
    ...fixed(100),
  },
  {
    field: "reason",
    headerName: "Why",
    minWidth: 260,
    flex: 3,
    valueFormatter: ({ value }) => value || NO_REASON,
    cellRenderer: ({ value }) =>
      value || (
        <Typography component="span" variant="inherit" color="text.secondary">
          {NO_REASON}
        </Typography>
      ),
    tooltipField: "reason",
  },
  { field: "model", headerName: "Model", ...fixed(150) },
  { field: "key", headerName: "API key", ...fixed(140) },
];

/**
 * The latest requests a guardrail matched, newest first. A row opens the
 * request in the gateway's request logs. Filters work on the loaded rows.
 */
export default function TriggeredRequestsTab({ delegatedPlaygroundAvailable }) {
  const navigate = useNavigate();
  const stacked = useCardLayout();
  const [searchParams] = useSearchParams();
  const [rule, setRule] = useState(searchParams.get("rule") || "all");
  const [action, setAction] = useState("all");
  const [search, setSearch] = useState("");

  const logs = useQuery({
    queryKey: ["agentcc-guardrail-matched-requests"],
    queryFn: async () => {
      // No gateway_id: the request-logs contract does not take it (a dev build
      // refuses the request), and the list is already scoped to the org.
      const { data } = await axios.get(endpoints.gateway.requestLogs, {
        params: {
          guardrail_triggered: true,
          limit: LIMIT,
          page: 1,
          ordering: "-started_at",
        },
      });
      const payload = data?.result ?? data ?? {};
      const results = Array.isArray(payload) ? payload : payload.results || [];
      const kept = results.filter(matchedLog);
      // The list's total, less the requests on this page that matched
      // nothing, so the header counts what the rows count and still says how
      // many more matched beyond the most recent ones loaded.
      const total = Array.isArray(payload)
        ? results.length
        : payload.count ?? results.length;
      return {
        count: Math.max(kept.length, total - (results.length - kept.length)),
        rows: kept.map(toRow),
      };
    },
    staleTime: 30000,
  });

  const rows = logs.data?.rows;
  const ruleIdsInRows = useMemo(
    () => [...new Set((rows || []).flatMap(ruleIds))],
    [rows],
  );
  // Keep a linked or selected ?rule= filter scoped to that rule even when
  // none of the latest 100 rows matched it, so traffic from other rules is
  // never shown silently under a rule-scoped view.
  const activeRule = rule;
  const ruleOptions = useMemo(() => {
    const ids =
      rule !== "all" && !ruleIdsInRows.includes(rule)
        ? [rule, ...ruleIdsInRows]
        : ruleIdsInRows;
    return ruleFilterOptions(ids);
  }, [rule, ruleIdsInRows]);
  const shown = useMemo(() => {
    if (!rows) return undefined;
    const query = search.trim().toLowerCase();
    return rows.filter(
      (row) =>
        (activeRule === "all" || ruleIds(row).includes(activeRule)) &&
        (action === "all" || row.action === action) &&
        (!query ||
          `${row.ruleLabel} ${row.rule} ${row.reason} ${row.model} ${row.requestId} ${row.key}`
            .toLowerCase()
            .includes(query)),
    );
  }, [rows, activeRule, action, search]);

  if (logs.isError) {
    return (
      <GatewayEmptyState
        variant="error"
        icon="logs"
        title="Matched requests could not be loaded"
        description="The request logs did not answer. Nothing is wrong with your rules."
        actionLabel="Try again"
        onAction={() => logs.refetch()}
      />
    );
  }
  if (rows && rows.length === 0) {
    const testCalls = delegatedPlaygroundAvailable !== false;
    return (
      <GatewayEmptyState
        icon="logs"
        title="No request has matched a rule yet"
        description={`Requests a guardrail blocks, warns on or logs appear here.${testCalls ? " Try one from the Test tab." : ""}`}
        actionLabel={testCalls ? "Open Test" : undefined}
        onAction={
          testCalls
            ? () => navigate(paths.dashboard.gateway.guardrails.playground)
            : undefined
        }
      />
    );
  }

  const openRequest = (row) =>
    navigate(
      `${paths.dashboard.gateway.logs}?request_id=${encodeURIComponent(row.requestId)}`,
    );
  const count = logs.data?.count ?? 0;
  const clear = () => {
    setRule("all");
    setAction("all");
    setSearch("");
  };

  return (
    <>
      <GatewayFilterBar
        search={search}
        onSearchChange={setSearch}
        searchPlaceholder="Search rule, reason, model, request id"
        actions={
          rows ? (
            <Typography typography="s2" color="text.secondary">
              {matchedCountText(count, rows.length, shown.length)}
            </Typography>
          ) : null
        }
      >
        <TextField
          select
          size="small"
          inputProps={{ "aria-label": "Rule" }}
          sx={{ ...FILTER_SELECT, minWidth: 170, maxWidth: "100%" }}
          value={activeRule}
          onChange={(event) => setRule(event.target.value)}
        >
          <MenuItem value="all">All rules</MenuItem>
          {ruleOptions.map(({ id, label }) => (
            <MenuItem
              key={id}
              value={id}
              sx={{ whiteSpace: "normal", overflowWrap: "anywhere" }}
            >
              {label}
            </MenuItem>
          ))}
        </TextField>
        <SegmentedFilter
          aria-label="Action"
          options={ACTION_OPTIONS}
          value={action}
          onChange={setAction}
        />
      </GatewayFilterBar>
      {stacked && logs.isLoading ? (
        <StackedCardsSkeleton />
      ) : stacked && !logs.isLoading && shown && shown.length > 0 ? (
        <TriggeredRequestCards
          rows={shown}
          actions={ACTIONS}
          reasonText={reasonText}
          onOpen={openRequest}
        />
      ) : (
        <GatewayGrid
          rowData={shown}
          loading={logs.isLoading}
          columnDefs={COLUMNS}
          rowHeight={ROW_HEIGHT.twoLine}
          getRowId={(params) => params.data.id}
          stateKey="gateway-guardrail-matched-requests"
          onRowClicked={(event) => openRequest(event.data)}
          rowStyle={{ cursor: "pointer" }}
          emptyState={{
            variant: "no-results",
            title:
              activeRule !== "all" && action === "all" && !search.trim()
                ? `No matches for this rule in the latest ${LIMIT} requests`
                : "No matched request fits these filters",
            actionLabel: activeRule !== "all" ? "Clear rule filter" : undefined,
            onAction: clear,
          }}
        />
      )}
    </>
  );
}

TriggeredRequestsTab.propTypes = {
  gatewayId: PropTypes.string,
  delegatedPlaygroundAvailable: PropTypes.bool,
};

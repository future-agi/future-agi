// The audit log (W4-7; W4-SCOPE §6 A2): one read over the dataset's
// versions, deleted rows, label moves, access, sharing, reviews, runs and
// evaluators, newest first, with filters and a before / after view per
// entry. Opened from Dataset settings › Audit log (scope dataset:<id>); the
// experiment and workspace scopes use the same drawer and audit endpoint.
import {
  Alert,
  Box,
  Button,
  Collapse,
  Divider,
  IconButton,
  MenuItem,
  Select,
  Stack,
  Typography,
} from "@mui/material";
import { QueryClientContext } from "@tanstack/react-query";
import PropTypes from "prop-types";
import React, { useContext, useEffect, useMemo, useState } from "react";
import Iconify from "src/components/iconify";
import SideDrawer from "src/components/side-drawer";
import {
  fetchAllAudit,
  isAuditLogConfigured,
  useAuditInfinite,
} from "src/api/develop/dataset-access";
import AccessUnavailableAlert from "src/sections/common/Access/AccessUnavailableState";
import { enqueueSnackbar } from "src/components/snackbar";
import { toCsv } from "src/sections/common/export/writers";
import {
  formatAuditFieldLabel,
  formatOrgAuditAction,
} from "src/api/accounts/organizationAuditLogs";
import { fToNow } from "src/utils/format-time";
import AuditAccessNotice from "./AuditAccessNotice";
import {
  actionChoices,
  AUDIT_CSV_COLUMNS,
  auditAccessDenial,
  auditCsvName,
  auditCsvRows,
  auditParams,
  DEFAULT_PERIOD,
  diffRows,
  groupByDay,
  PERIODS,
  sentenceOf,
} from "./auditModel";

const AUDIT_DRAWER_WIDTH = 720;

function downloadCsvFile(data, name) {
  const blob = new Blob([data], { type: "text/csv;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
  return blob;
}

// Drops the scope's cached pages, whatever their filters, and ignores reads
// under way, so a page that loads later is newer than the refusal. A mounted
// query is reset, not removed, or the panel would keep its old pages. Neither
// starts a read.
function dropAuditPages(queryClient, scope) {
  const cache = queryClient?.getQueryCache();
  cache?.findAll({ queryKey: ["audit", { scope }] }).forEach((query) => {
    if (query.getObserversCount() > 0) query.reset();
    else cache.remove(query);
  });
}

function PanelTitle({ title, onClose }) {
  return (
    <Stack direction="row" alignItems="center" spacing={1}>
      <Typography variant="m3" fontWeight={600} sx={{ flex: 1 }}>
        Audit log{title ? ` · ${title}` : ""}
      </Typography>
      {onClose ? (
        <IconButton size="small" aria-label="Close audit log" onClick={onClose}>
          <Iconify icon="solar:close-linear" width={16} />
        </IconButton>
      ) : null}
    </Stack>
  );
}
PanelTitle.propTypes = { title: PropTypes.string, onClose: PropTypes.func };

function Filter({ label, value, onChange, options }) {
  return (
    <Stack direction="row" alignItems="center" spacing={0.75}>
      <Typography variant="s2" color="text.secondary">
        {label}
      </Typography>
      <Select
        size="small"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        inputProps={{ "aria-label": label || "Period" }}
        // The drawer sits above Dataset settings, so its menus go above it.
        MenuProps={{ sx: { zIndex: (t) => t.zIndex.modal + 2 } }}
        sx={{
          minWidth: 140,
          typography: "s2",
          "& .MuiSelect-select": { py: 0.5 },
        }}
      >
        {options.map((o) => (
          <MenuItem key={o.key} value={o.key} sx={{ typography: "s2" }}>
            {o.label}
          </MenuItem>
        ))}
      </Select>
    </Stack>
  );
}
Filter.propTypes = {
  label: PropTypes.string,
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  options: PropTypes.array.isRequired,
};

function EntryRow({ entry }) {
  const [open, setOpen] = useState(false);
  const rows = diffRows(entry);
  const displaySentence = entry.action_label
    ? sentenceOf(entry)
    : `${entry.actor?.name ?? "Someone"} ${formatOrgAuditAction(entry.action).toLowerCase()}`;
  const normalizedLabel = String(entry.action_label || entry.action || "")
    .trim()
    .toLowerCase();
  const normalizedSummary = String(entry.summary || "")
    .trim()
    .toLowerCase();
  const showSummary =
    Boolean(normalizedSummary) && normalizedSummary !== normalizedLabel;

  return (
    <Box
      sx={{ borderBottom: 1, borderColor: "divider" }}
      data-testid="audit-entry"
    >
      <Box
        role="button"
        tabIndex={0}
        aria-expanded={open}
        onClick={() => rows.length > 0 && setOpen((v) => !v)}
        onKeyDown={(e) => {
          if ((e.key === "Enter" || e.key === " ") && rows.length > 0) {
            e.preventDefault();
            setOpen((v) => !v);
          }
        }}
        sx={{
          py: 1,
          px: 0.75,
          borderRadius: 0.75,
          cursor: rows.length ? "pointer" : "default",
          display: "flex",
          gap: 1,
          alignItems: "baseline",
          "&:hover": rows.length ? { bgcolor: "action.hover" } : undefined,
        }}
      >
        <Iconify
          icon={
            open
              ? "solar:alt-arrow-down-linear"
              : "solar:alt-arrow-right-linear"
          }
          width={13}
          sx={{ opacity: rows.length ? 0.7 : 0 }}
        />
        <Typography variant="s2" sx={{ flex: 1 }}>
          <b>{displaySentence}</b>
          {showSummary ? ` · ${entry.summary}` : ""}
          {entry.scope?.kind === "experiment" && entry.scope?.name
            ? ` · ${entry.scope.name}`
            : ""}
        </Typography>
        <Typography
          variant="s3"
          color="text.secondary"
          sx={{ whiteSpace: "nowrap" }}
        >
          {fToNow(entry.at)}
        </Typography>
      </Box>
      <Collapse in={open && rows.length > 0} unmountOnExit>
        <Box sx={{ pl: 3, pb: 1.25 }} data-testid="audit-diff">
          <Box
            sx={{
              display: "grid",
              gridTemplateColumns: "160px 1fr 1fr",
              columnGap: 2,
              rowGap: 0.5,
            }}
          >
            <Typography variant="s3" color="text.secondary" />
            <Typography variant="s3" color="text.secondary">
              Before
            </Typography>
            <Typography variant="s3" color="text.secondary">
              After
            </Typography>
            {rows.map((r) => (
              <React.Fragment key={r.field}>
                <Typography variant="s3" color="text.secondary">
                  {formatAuditFieldLabel(r.field)}
                </Typography>
                <Typography variant="s2" sx={{ wordBreak: "break-word" }}>
                  {r.before}
                </Typography>
                <Typography variant="s2" sx={{ wordBreak: "break-word" }}>
                  {r.after}
                </Typography>
              </React.Fragment>
            ))}
          </Box>
          {entry.note && (
            <Typography
              variant="s3"
              color="text.secondary"
              sx={{ display: "block", mt: 0.75 }}
            >
              {entry.note}
            </Typography>
          )}
        </Box>
      </Collapse>
    </Box>
  );
}
EntryRow.propTypes = { entry: PropTypes.object.isRequired };

/**
 * The audit log itself (filters, day groups, entries): the drawer's content,
 * and Settings › Audit log's page (W4 §9, M6) with `scope=workspace:<id>`.
 */
export function AuditLogPanel({ scope, title, enabled = true, onClose }) {
  const [now] = useState(() => Date.now());
  const [groupKey, setGroupKey] = useState("all");
  const [actor, setActor] = useState("anyone");
  const [period, setPeriod] = useState(DEFAULT_PERIOD);
  const [facets, setFacets] = useState({ groups: [], actors: [] });
  const configured = isAuditLogConfigured();
  const params = useMemo(
    () =>
      auditParams({
        scope,
        groupKey,
        groups: facets.groups,
        actor: actor === "anyone" ? null : actor,
        period,
        now,
      }),
    [scope, groupKey, facets.groups, actor, period, now],
  );
  const {
    data,
    error,
    isLoading,
    isError,
    isSuccess,
    isFetching,
    refetch,
    fetchNextPage,
    hasNextPage,
    isFetchingNextPage,
  } = useAuditInfinite(params, {
    enabled: enabled && Boolean(scope),
  });
  const errorStatus = Number(
    error?.response?.status ?? error?.statusCode ?? error?.status,
  );
  // On 403/404 authorization refusal, clear previously cached history/facets
  // and disable export so revoked readers cannot view or export stale entries.
  const isAuthDenied = isError && (errorStatus === 403 || errorStatus === 404);
  useEffect(() => {
    if (isAuthDenied) {
      setFacets((prev) =>
        prev.groups.length || prev.actors.length
          ? { groups: [], actors: [] }
          : prev,
      );
    }
  }, [isAuthDenied]);
  // The last license or plan refusal of this scope, from a read or an export.
  // An outage says nothing about access: only a newer successful read ends it.
  const queryClient = useContext(QueryClientContext);
  const [refusal, setRefusal] = useState(null);
  const readDenial = isError ? auditAccessDenial(error) : null;
  if (refusal && refusal.scope !== scope) {
    // Another scope is open: no name of the refused one stays in its filters.
    setRefusal(null);
    setFacets({ groups: [], actors: [] });
    setGroupKey("all");
    setActor("anyone");
  } else if (readDenial) {
    if (refusal?.code !== readDenial) setRefusal({ scope, code: readDenial });
  } else if (refusal && isSuccess) {
    setRefusal(null);
  }
  const denial = readDenial ?? refusal?.code;
  useEffect(() => {
    if (readDenial) dropAuditPages(queryClient, scope);
  }, [readDenial, queryClient, scope]);
  const pages = isAuthDenied ? [] : data?.pages?.map((p) => p.data) ?? [];
  const first = pages[0];
  const incomplete = first?.coverage?.complete === false;
  if (
    !isAuthDenied &&
    first &&
    (first.groups !== facets.groups || first.actors !== facets.actors) &&
    groupKey === "all" &&
    actor === "anyone"
  )
    setFacets({ groups: first.groups ?? [], actors: first.actors ?? [] });
  const entries = pages.flatMap((p) => p?.entries ?? []);
  const [exporting, setExporting] = useState(false);
  const exportCsv = async () => {
    setExporting(true);
    try {
      const all = await fetchAllAudit(params);
      if (!Array.isArray(all) || all.length === 0) {
        enqueueSnackbar("No audit entries to export.", { variant: "info" });
        return;
      }
      const rows = auditCsvRows(all);
      const csv = toCsv(rows, AUDIT_CSV_COLUMNS);
      const name = `${incomplete ? "recorded-" : ""}${auditCsvName(title)}`;
      downloadCsvFile(csv, name);
      enqueueSnackbar(
        `Saved ${name} · ${all.length} entries${incomplete ? " · incomplete history" : ""}`,
        { variant: incomplete ? "warning" : "success" },
      );
    } catch (exportError) {
      const code = auditAccessDenial(exportError);
      if (code) {
        // The license ended while the log was open. The notice replaces the
        // history now, and the new read tells whether access is back.
        dropAuditPages(queryClient, scope);
        setRefusal({ scope, code });
        refetch();
        return;
      }
      enqueueSnackbar("Couldn't read the audit log. Try again.", {
        variant: "error",
      });
    } finally {
      setExporting(false);
    }
  };
  const days = groupByDay(entries, now);
  const actionOptions = [
    { key: "all", label: "All" },
    ...actionChoices(facets.groups),
  ];
  const actorOptions = [
    { key: "anyone", label: "Anyone" },
    ...facets.actors.map((a) => ({ key: a.id, label: a.name })),
  ];

  const readFailure = isError && !readDenial && (
    <Alert
      severity="error"
      sx={{ mt: 2 }}
      action={
        <Button
          color="inherit"
          size="small"
          onClick={() => refetch()}
          disabled={isFetching}
        >
          Retry
        </Button>
      }
    >
      {"Couldn't load the audit log. Try again."}
    </Alert>
  );

  if (denial) {
    return (
      <Box sx={{ p: 2 }} data-testid="audit-drawer">
        <PanelTitle title={title} onClose={onClose} />
        <Box sx={{ mt: 1.5 }}>
          <AuditAccessNotice code={denial} testIdPrefix="workspace-audit" />
        </Box>
        {readFailure}
      </Box>
    );
  }

  return (
    <Box
      sx={{ p: 2, display: "flex", flexDirection: "column", height: "100%" }}
      data-testid="audit-drawer"
    >
      <PanelTitle title={title} onClose={onClose} />
      {incomplete && (
        <Alert severity="warning" sx={{ mt: 1.5 }}>
          {first.coverage.notice}
        </Alert>
      )}
      <Stack
        direction="row"
        spacing={2}
        sx={{ mt: 1.5, flexWrap: "wrap", rowGap: 1 }}
      >
        <Filter
          label="Action"
          value={groupKey}
          onChange={setGroupKey}
          options={actionOptions}
        />
        <Filter
          label="Person"
          value={actor}
          onChange={setActor}
          options={actorOptions}
        />
        <Filter
          label=""
          value={period}
          onChange={setPeriod}
          options={PERIODS}
        />
      </Stack>
      <Stack direction="row" alignItems="center" sx={{ mt: 1 }}>
        <Typography variant="s3" color="text.secondary" sx={{ flex: 1 }}>
          {first
            ? `${first.total} ${first.total === 1 ? "entry" : "entries"}`
            : ""}
        </Typography>
        {/* W4-7 (§9 W3 B integration, M6): the filtered log as CSV. */}
        <Button
          size="small"
          startIcon={<Iconify icon="solar:download-linear" width={14} />}
          disabled={!first?.total || exporting || isAuthDenied}
          onClick={exportCsv}
          data-testid="audit-export-csv"
        >
          {incomplete ? "Export recorded CSV" : "Export CSV"}
        </Button>
      </Stack>
      <Divider sx={{ mt: 1 }} />
      <Box sx={{ flex: 1, overflowY: "auto" }}>
        {!configured && (
          <AccessUnavailableAlert
            title="Audit log unavailable"
            description="This server doesn't serve the audit log, so there is nothing to show or export."
            testId="audit-unavailable"
          />
        )}
        {readFailure}
        {isLoading && (
          <Typography
            role="status"
            variant="s2"
            color="text.secondary"
            sx={{ display: "block", py: 3, textAlign: "center" }}
          >
            Loading audit log...
          </Typography>
        )}
        {isSuccess && entries.length === 0 && (
          <Typography
            variant="s2"
            color="text.secondary"
            sx={{ display: "block", py: 3, textAlign: "center" }}
          >
            {incomplete
              ? "No recorded events match these filters."
              : "Nothing matches these filters."}
          </Typography>
        )}
        {days.map((d) => (
          <Box key={d.label} data-testid="audit-day">
            <Typography
              variant="s3"
              fontWeight={600}
              color="text.secondary"
              sx={{ display: "block", pt: 1.5, pb: 0.5 }}
            >
              {d.label}
            </Typography>
            {d.entries.map((e) => (
              <EntryRow key={e.id} entry={e} />
            ))}
          </Box>
        ))}
        {hasNextPage && (
          <Box sx={{ py: 1.5, textAlign: "center" }}>
            <Button
              size="small"
              onClick={() => fetchNextPage()}
              disabled={isFetchingNextPage}
            >
              Show more
            </Button>
          </Box>
        )}
      </Box>
    </Box>
  );
}

AuditLogPanel.propTypes = {
  scope: PropTypes.string,
  title: PropTypes.string,
  enabled: PropTypes.bool,
  onClose: PropTypes.func,
};

export default function AuditDrawer({ open, onClose, scope, title }) {
  return (
    <SideDrawer
      anchor="right"
      open={open}
      onClose={onClose}
      // Above Dataset settings (a modal), which opens it.
      sx={{ zIndex: (t) => t.zIndex.modal + 1 }}
      PaperProps={{ sx: { width: AUDIT_DRAWER_WIDTH, maxWidth: "100vw" } }}
      // Keep the page visible behind it, like the dataset side drawers.
      ModalProps={{
        BackdropProps: {
          "data-testid": "audit-drawer-backdrop",
          style: { backgroundColor: "transparent" },
        },
      }}
    >
      <AuditLogPanel
        scope={scope}
        title={title}
        enabled={Boolean(open)}
        onClose={onClose}
      />
    </SideDrawer>
  );
}

AuditDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  scope: PropTypes.string,
  title: PropTypes.string,
};

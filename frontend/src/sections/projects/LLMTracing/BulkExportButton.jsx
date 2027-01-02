import { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, MenuItem, Select, Typography } from "@mui/material";
import axios, { endpoints } from "src/utils/axios";
import IntegrationAdminOnly from "src/sections/settings/integrations/IntegrationAdminOnly";
import { useCanManageIntegrations } from "src/sections/settings/integrations/access";
import BulkExportScheduleDialog from "./BulkExportScheduleDialog";
import BulkExportSchedulesDialog from "./BulkExportSchedulesDialog";
import { fetchExportColumns } from "./bulkExportCatalog";
import { requestErrorMessage } from "./exportScheduleAccess";
import {
  ATTRIBUTE_KEY_BUDGET_MESSAGE,
  isAttributeKeyBudgetError,
} from "./traceAttributeRequest";

const isPending = (job) =>
  job?.status === "queued" || job?.status === "running";

export default function BulkExportButton({
  projectId,
  rowType,
  filters,
  attributeKeys = [],
  bookmarkedOnly = false,
  topic = "",
  compact = false,
  onOpenDialog,
  unavailableReason,
}) {
  // Scheduling is open to the roles the API allows (exportScheduleAccess.js);
  // one-off exports and reading the schedules stay open to every member.
  const canManageSchedules = useCanManageIntegrations();
  const [format, setFormat] = useState("csv");
  const [fields, setFields] = useState([]);
  const [fieldsFor, setFieldsFor] = useState(null);
  const [compression, setCompression] = useState("none");
  const [optionsDialog, setOptionsDialog] = useState(null);
  const [managingSchedules, setManagingSchedules] = useState(false);
  const [notice, setNotice] = useState("");

  const exportFilters = useMemo(
    () => ({
      filters: filters || [],
      ...(rowType === "traces" ? { attribute_keys: attributeKeys } : {}),
      ...(rowType === "traces" && bookmarkedOnly ? { bookmarked: true } : {}),
      ...(rowType !== "spans" && topic ? { topic } : {}),
    }),
    [filters, rowType, attributeKeys, bookmarkedOnly, topic],
  );
  const exportFiltersKey = JSON.stringify(exportFilters);
  // An export belongs to the project, rows and filters it was started for.
  const scopeKey = JSON.stringify([projectId, rowType, exportFiltersKey]);
  const scopeGen = useRef(0);

  useEffect(() => {
    setFields([]);
    setFieldsFor(null);
    setNotice("");
    setOptionsDialog(null);
    setManagingSchedules(false);
  }, [projectId, rowType]);
  const [job, setJob] = useState(null);
  const [creating, setCreating] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const [error, setError] = useState("");
  const [pollAttempt, setPollAttempt] = useState(0);
  const creatingRef = useRef(false);
  const mounted = useRef(true);

  useEffect(() => {
    scopeGen.current += 1;
    setJob(null);
    setError("");
    setPollAttempt(0);
    creatingRef.current = false;
    setCreating(false);
    setDownloading(false);
  }, [scopeKey]);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    // Creation never returns a download URL, even if a fast worker has
    // already finished. Obtain it only from the scoped status endpoint.
    if (!job?.id || (!isPending(job) && job.status !== "completed"))
      return undefined;
    let cancelled = false;
    let timer;
    const poll = async () => {
      try {
        const { data } = await axios.get(
          endpoints.project.bulkExportStatus(job.id),
        );
        if (cancelled) return;
        setJob(data);
        setError("");
        if (isPending(data)) timer = setTimeout(poll, 1500);
      } catch {
        if (!cancelled) setError("Could not check export status.");
      }
    };
    timer = setTimeout(poll, 1500);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
    // A poll updates status without restarting this job's polling loop.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [job?.id, pollAttempt]);

  const createExport = async () => {
    if (creatingRef.current || downloading || isPending(job)) return;
    const gen = scopeGen.current;
    const isCurrent = () => mounted.current && scopeGen.current === gen;
    creatingRef.current = true;
    setCreating(true);
    setError("");
    setNotice("");
    setJob(null);
    try {
      let sendFields = fields;
      if (fields.length && fieldsFor !== exportFiltersKey) {
        const columns = await fetchExportColumns(
          projectId,
          rowType,
          exportFiltersKey,
        );
        if (!isCurrent()) return;
        const known = new Set(columns.map((c) => c.id));
        sendFields = fields.filter((id) => known.has(id));
        if (!sendFields.length) {
          setError(
            "None of the picked fields are in this view any more. Open Export options and pick fields again.",
          );
          return;
        }
        setFields(sendFields);
        setFieldsFor(exportFiltersKey);
        if (sendFields.length < fields.length)
          setNotice(
            "Fields no longer in this view were left out of the export.",
          );
      }
      const { data } = await axios.post(endpoints.project.createBulkExport, {
        project_id: projectId,
        row_type: rowType,
        filters: exportFilters,
        format,
        ...(sendFields.length || compression !== "none"
          ? { fields: sendFields, compression }
          : {}),
      });
      if (isCurrent()) setJob(data);
    } catch (e) {
      if (isCurrent()) {
        if (isAttributeKeyBudgetError(e)) {
          setError(ATTRIBUTE_KEY_BUDGET_MESSAGE);
        } else {
          const reason = requestErrorMessage(e, "");
          setError(
            reason
              ? `Export could not be queued: ${reason}`
              : "Export could not be queued. Please retry.",
          );
        }
      }
    } finally {
      if (isCurrent()) {
        creatingRef.current = false;
        setCreating(false);
      }
    }
  };

  const downloadExport = async () => {
    if (downloading || creatingRef.current) return;
    const gen = scopeGen.current;
    const isCurrent = () => mounted.current && scopeGen.current === gen;
    setDownloading(true);
    setError("");
    try {
      // Reauthorize and re-sign on every click; a completed job's cached URL
      // can expire while the page stays open after polling has stopped.
      const { data } = await axios.get(
        endpoints.project.bulkExportStatus(job.id),
      );
      if (!isCurrent()) return;
      if (data.status !== "completed" || !data.download_url)
        throw new Error("Download unavailable");
      setJob(data);
      const link = document.createElement("a");
      link.href = data.download_url;
      link.download = "";
      link.rel = "noopener noreferrer";
      document.body.appendChild(link);
      link.click();
      link.remove();
    } catch {
      if (isCurrent()) setError("Could not download export. Please retry.");
    } finally {
      if (isCurrent()) setDownloading(false);
    }
  };

  const openOptions = (type) => {
    setOptionsDialog(type);
    onOpenDialog?.();
  };

  return (
    <Box
      aria-label={compact ? "Export" : undefined}
      role={compact ? "group" : undefined}
      sx={
        compact
          ? {
              display: "grid",
              gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
              width: "100%",
              gap: 0.75,
              alignItems: "center",
              borderTop: "1px solid",
              borderBottom: "1px solid",
              borderColor: "divider",
              py: 1,
              "& [role='status'], & [role='alert']": { gridColumn: "1 / -1" },
            }
          : { display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }
      }
    >
      {/* Only one-shot exports need the installation's own private storage;
          saved schedules write to the customer's destination. */}
      {unavailableReason ? (
        <Typography variant="caption" role="status">
          {unavailableReason}
        </Typography>
      ) : (
        <>
          <Select
            size="small"
            value={format}
            onChange={(event) => setFormat(event.target.value)}
            inputProps={{ "aria-label": "Export format" }}
            disabled={creating || isPending(job)}
          >
            <MenuItem value="csv">CSV</MenuItem>
            <MenuItem value="parquet">Parquet</MenuItem>
          </Select>
          <Button
            size="small"
            onClick={createExport}
            disabled={!projectId || creating || downloading || isPending(job)}
          >
            Export all rows
          </Button>
          <Button
            size="small"
            onClick={() => openOptions("export")}
            disabled={!projectId || creating || isPending(job)}
          >
            Export options
          </Button>
        </>
      )}
      <IntegrationAdminOnly allowed={canManageSchedules}>
        <Button
          size="small"
          onClick={() => openOptions("schedule")}
          disabled={
            !canManageSchedules || !projectId || creating || isPending(job)
          }
        >
          Schedule export
        </Button>
      </IntegrationAdminOnly>
      <Button
        size="small"
        onClick={() => {
          setManagingSchedules(true);
          onOpenDialog?.();
        }}
        disabled={!projectId}
      >
        Manage schedules
      </Button>
      {managingSchedules && (
        <BulkExportSchedulesDialog
          projectId={projectId}
          onClose={() => setManagingSchedules(false)}
        />
      )}
      {optionsDialog && (
        <BulkExportScheduleDialog
          schedule={optionsDialog === "schedule"}
          projectId={projectId}
          rowType={rowType}
          filters={exportFilters}
          format={format}
          initialFields={fields}
          initialCompression={compression}
          onApply={(nextFields, nextCompression) => {
            setFields(nextFields);
            setFieldsFor(exportFiltersKey);
            setCompression(nextCompression);
            setNotice("");
          }}
          onClose={() => setOptionsDialog(null)}
        />
      )}
      {(creating || isPending(job)) && (
        <Typography variant="caption" role="status">
          Preparing export{job?.row_count ? ` (${job.row_count} rows)` : ""}…
        </Typography>
      )}
      {notice && (
        <Typography variant="caption" role="status">
          {notice}
        </Typography>
      )}
      {job?.status === "completed" && job.download_url && (
        <Button
          size="small"
          onClick={downloadExport}
          disabled={creating || downloading}
        >
          Download export
        </Button>
      )}
      {(error || job?.error || job?.status === "failed") && (
        <Typography variant="caption" role="alert">
          {error ||
            job?.error ||
            "Export could not be completed. Please retry."}
        </Typography>
      )}
      {error && isPending(job) && (
        <Button
          size="small"
          onClick={() => {
            setError("");
            setPollAttempt((value) => value + 1);
          }}
        >
          Retry export status
        </Button>
      )}
    </Box>
  );
}

BulkExportButton.propTypes = {
  projectId: PropTypes.string,
  rowType: PropTypes.oneOf(["traces", "spans", "sessions"]).isRequired,
  filters: PropTypes.array,
  attributeKeys: PropTypes.arrayOf(PropTypes.string),
  bookmarkedOnly: PropTypes.bool,
  topic: PropTypes.string,
  compact: PropTypes.bool,
  onOpenDialog: PropTypes.func,
  unavailableReason: PropTypes.string,
};

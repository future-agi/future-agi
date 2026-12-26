import { useEffect, useRef, useState } from "react";
import { v4 as uuid } from "uuid";
import { IMPORTS_PATH } from "./mappingModel";
import { waitForImportJob } from "./importSourcesApi";
import { useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { getRequestErrorMessage } from "src/utils/errorUtils";
import { notifyProductionImport } from "./productionImportEvents";

// The kind of row source an import records, for the sheet's kind of selection.
// The server takes each row's trace, span and session from the row's own span.
const SOURCE_KIND = { traces: "trace", spans: "span", sessions: "session" };

const sessionIdsOf = (selected) => [
  ...new Set(selected.map((item) => item.session_id).filter(Boolean)),
];
const isCount = (value) => Number.isInteger(value) && value >= 0;

/**
 * Writes the sheet's selection into a dataset. Rows go in at once and the
 * answer counts them; a row imported before is skipped. `asTasks` (sessions
 * into a task suite) writes one row per session through the imports job.
 */
export default function useProductionImport({
  projectId,
  kind,
  selected,
  mapping,
  columns,
  target,
  name,
  asTasks = false,
  onClose,
}) {
  const navigate = useNavigate();
  const client = useQueryClient();
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);
  const [pending, setPending] = useState(null);
  const running = useRef(false);
  const reviewed = useRef(null);
  const controller = useRef(null);
  useEffect(() => () => controller.current?.abort(), []);

  const commitTasks = async () =>
    (
      await axios.post(IMPORTS_PATH, {
        ...reviewed.current.body,
        op: "commit",
        preview_id: reviewed.current.previewId,
        idempotency_key: reviewed.current.key,
      })
    ).data.result;

  const acceptTasks = async () => {
    const body = {
      source: {
        kind: "sessions",
        project_id: projectId,
        session_ids: sessionIdsOf(selected),
      },
      target: { dataset_id: target },
      shape: "row",
      dedupe: "source_session_id",
    };
    const signature = JSON.stringify(body);
    // The same selection keeps its preview and request key, so a retry never
    // adds the sessions twice.
    if (reviewed.current?.signature !== signature) {
      const preview = (
        await axios.post(IMPORTS_PATH, { ...body, op: "preview" })
      ).data.result;
      reviewed.current = {
        signature,
        body,
        previewId: preview.preview_id,
        key: uuid(),
        total: preview.total,
        skipped: preview.summary.skip_duplicates,
      };
    }
    if (reviewed.current.total === 0)
      return {
        id: target,
        completed: true,
        added: 0,
        skipped: reviewed.current.skipped,
      };
    const job = await commitTasks();
    if (!job.job_id) throw new Error("Import was not accepted.");
    return { id: target, jobId: job.job_id };
  };

  const acceptRows = async () => {
    const isNew = target === "__new__";
    const mapped = mapping.map((row) => ({
      ...row,
      col_name: row.col_name.trim(),
    }));
    const existing = new Set(columns.map((column) => column.name));
    const sessionIds = sessionIdsOf(selected);
    const payload = {
      project: projectId,
      bulk_sync: true,
      span_ids: selected.map((item) => item.span_id),
      ...(SOURCE_KIND[kind] ? { source_kind: SOURCE_KIND[kind] } : {}),
      ...(kind === "sessions" && sessionIds.length > 0
        ? { session_ids: sessionIds }
        : {}),
      ...(isNew
        ? { new_dataset_name: name.trim(), mapping_config: mapped }
        : {
            dataset_id: target,
            mapping_config: mapped.filter((row) => existing.has(row.col_name)),
            new_mapping_config: mapped.filter(
              (row) => !existing.has(row.col_name),
            ),
          }),
    };
    const endpoint = isNew
      ? apiPath("/tracer/dataset/add_to_new_dataset/")
      : apiPath("/tracer/dataset/add_to_existing_dataset/");
    const result = (await axios.post(endpoint, payload)).data.result;
    if (
      result.status !== "completed" ||
      !isCount(result.added) ||
      !isCount(result.skipped)
    )
      throw new Error(
        "Import completion counts are unavailable. Please retry.",
      );
    return {
      id: result.dataset_id,
      completed: true,
      added: result.added,
      skipped: result.skipped,
    };
  };

  const submit = async () => {
    if (running.current) return;
    running.current = true;
    setError(null);
    setBusy(true);
    let accepted = pending;
    controller.current = new AbortController();
    const signal = controller.current.signal;
    try {
      if (!accepted) {
        accepted = await (asTasks ? acceptTasks() : acceptRows());
        setPending(accepted);
      } else if (accepted.jobId) {
        // A job that never started is sent again under the same request key.
        await commitTasks();
      }
      if (accepted.jobId) {
        const done = await waitForImportJob(accepted.jobId, signal);
        accepted = {
          ...accepted,
          added: done.added,
          // The job skips again what another import added since the preview.
          skipped:
            (reviewed.current?.skipped ?? 0) + (done.skipped_duplicates ?? 0),
        };
      }
      client.invalidateQueries({ queryKey: ["develop"] });
      client.invalidateQueries({
        queryKey: ["get-dataset-columns", accepted.id],
      });
      notifyProductionImport(accepted.id);
      // The sheet was closed meanwhile: say the outcome, stay on this page.
      if (!signal.aborted) {
        onClose();
        navigate(`/dashboard/develop/${accepted.id}?tab=data`);
      }
      enqueueSnackbar(
        `${accepted.added} added, ${accepted.skipped} skipped (already imported).`,
        {
          variant: "success",
        },
      );
    } catch (e) {
      if (e.terminal) {
        // The form opens again: the same selection runs the same job once more.
        // The worker may still retry by itself, so this claims no count.
        setPending(null);
        setError(
          /same request key/.test(e.message)
            ? "The import did not finish. Try again; a session is never added twice."
            : e.message,
        );
      } else {
        setError(
          accepted
            ? "Import accepted, but completion is not confirmed yet. Check import again; the rows will not be submitted twice."
            : getRequestErrorMessage(e, "Could not import the selected data."),
        );
      }
    } finally {
      setBusy(false);
      running.current = false;
    }
  };
  return { submit, busy, pending, error, setError };
}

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

async function rowCount(id) {
  const response = await axios.get(
    apiPath("/model-hub/develops/{dataset_id}/get-dataset-table/", {
      dataset_id: id,
    }),
    { params: { current_page_index: 0, page_size: 1 }, timeout: 10_000 },
  );
  const count = response.data.result.metadata.total_rows;
  if (!Number.isInteger(count) || count < 0)
    throw new Error("Dataset progress is unavailable.");
  return count;
}

// The kind of row source an import records, for the sheet's kind of selection.
// The server takes each row's trace, span and session from the row's own span.
const SOURCE_KIND = { traces: "trace", spans: "span", sessions: "session" };

export default function useProductionImport({
  projectId,
  kind,
  selected,
  mapping,
  columns,
  target,
  name,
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
  const submit = async () => {
    if (running.current) return;
    running.current = true;
    setError(null);
    setBusy(true);
    let accepted = pending;
    controller.current = new AbortController();
    const signal = controller.current.signal;
    const jobSupported =
      target !== "__new__" &&
      kind === "traces" &&
      selected.length > 0 &&
      selected.length <= 100 &&
      selected.every((item) => item.trace_id) &&
      mapping.every((row) =>
        columns.some((column) => column.name === row.col_name.trim()),
      );
    try {
      if (!accepted && jobSupported) {
        const body = {
          source: {
            kind: "traces",
            project_id: projectId,
            trace_ids: [...new Set(selected.map((item) => item.trace_id))],
          },
          target: { dataset_id: target },
          mapping: mapping.map((row) => ({
            target: row.col_name.trim(),
            from: { field: row.span_field },
          })),
        };
        const signature = JSON.stringify(body);
        if (reviewed.current?.signature !== signature) {
          const preview = (
            await axios.post(IMPORTS_PATH, { ...body, op: "preview" })
          ).data.result;
          reviewed.current = {
            signature,
            body,
            previewId: preview.preview_id,
            key: uuid(),
          };
        }
        const result = (
          await axios.post(IMPORTS_PATH, {
            ...reviewed.current.body,
            op: "commit",
            preview_id: reviewed.current.previewId,
            idempotency_key: reviewed.current.key,
          })
        ).data.result;
        if (!result.job_id) throw new Error("Import was not accepted.");
        accepted = { id: target, jobId: result.job_id };
        setPending(accepted);
      }
      if (!accepted) {
        const isNew = target === "__new__";
        const boundedBulk = kind !== "sessions";
        const baseline = isNew || boundedBulk ? 0 : await rowCount(target);
        const mapped = mapping.map((row) => ({
          ...row,
          col_name: row.col_name.trim(),
        }));
        const existing = new Set(columns.map((column) => column.name));
        const sessionIds = [
          ...new Set(selected.map((item) => item.session_id).filter(Boolean)),
        ];
        const payload = {
          project: projectId,
          ...(boundedBulk ? { bulk_sync: true } : {}),
          span_ids: selected.map((item) => item.span_id),
          ...(SOURCE_KIND[kind] ? { source_kind: SOURCE_KIND[kind] } : {}),
          ...(kind === "sessions" && sessionIds.length > 0
            ? { session_ids: sessionIds }
            : {}),
          ...(isNew
            ? { new_dataset_name: name.trim(), mapping_config: mapped }
            : {
                dataset_id: target,
                mapping_config: mapped.filter((row) =>
                  existing.has(row.col_name),
                ),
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
          boundedBulk &&
          (result.status !== "completed" ||
            !Number.isInteger(result.added) ||
            result.added < 0 ||
            !Number.isInteger(result.skipped) ||
            result.skipped < 0)
        )
          throw new Error(
            "Import completion counts are unavailable. Please retry.",
          );
        accepted = {
          id: result.dataset_id,
          minimum: baseline + selected.length,
          completed: boundedBulk,
          added: result.added,
          skipped: result.skipped,
        };
        setPending(accepted);
      }
      if (accepted.jobId) {
        if (pending?.jobId && reviewed.current) {
          await axios.post(IMPORTS_PATH, {
            ...reviewed.current.body,
            op: "commit",
            preview_id: reviewed.current.previewId,
            idempotency_key: reviewed.current.key,
          });
        }
        await waitForImportJob(accepted.jobId, signal);
      } else {
        const deadline = Date.now() + 60_000;
        while (
          !accepted.completed &&
          (await rowCount(accepted.id)) < accepted.minimum
        ) {
          signal.throwIfAborted();
          if (Date.now() >= deadline)
            throw new Error("Import is still processing.");
          await new Promise((resolve) => setTimeout(resolve, 1000));
        }
      }
      client.invalidateQueries({ queryKey: ["develop"] });
      client.invalidateQueries({
        queryKey: ["get-dataset-columns", accepted.id],
      });
      notifyProductionImport(accepted.id);
      onClose();
      navigate(`/dashboard/develop/${accepted.id}?tab=data`);
      enqueueSnackbar(
        accepted.completed
          ? `${accepted.added} added, ${accepted.skipped} skipped (already imported).`
          : "Imported rows are ready in the dataset.",
        {
          variant: "success",
        },
      );
    } catch (e) {
      setError(
        accepted && !e.terminal
          ? "Import accepted, but completion is not confirmed yet. Check import again; the rows will not be submitted twice."
          : getRequestErrorMessage(e, "Could not import the selected data."),
      );
    } finally {
      setBusy(false);
      running.current = false;
    }
  };
  return { submit, busy, pending, error, setError };
}

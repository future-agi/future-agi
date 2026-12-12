// the interface contract-8b (lane w3-rows-in A10): the dataset header's notice when a
// knowledge base document its goldens cite has changed:
// `Refund policy changed · 3 goldens cite changed passages · Regenerate`.
// Regenerate asks IM1 (generate `mode: "kb_refresh"`) for the new answer,
// context and citation of those goldens and puts them in the change set;
// Save version keeps them. When the answer lists passages the dataset does
// not cite yet, the banner offers to add them as new rows. Renders nothing
// when neither applies.
import React, { useMemo } from "react";
import PropTypes from "prop-types";
import { Button, Stack, Typography } from "@mui/material";
import { alpha } from "@mui/material/styles";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import axios from "src/utils/axios";
import Iconify from "src/components/iconify";
import { getRequestErrorMessage } from "src/utils/errorUtils";
import { useChangeSetStore } from "src/sections/develop-detail/DataTab/Versions/changeSetStore";
import { toPendingOps } from "src/sections/develop/AddRowDrawer/fileImport";
import { prototypeImportOperationOffered } from "src/sections/common/Collab/routeOffer";
import useDatasetColumnsLite from "src/sections/develop/useDatasetColumnsLite";
import { IMPORTS_PATH } from "src/sections/common/AddData/mappingModel";

const body = (datasetId, op) => ({
  op,
  source: { kind: "generate", mode: "kb_refresh" },
  target: { dataset_id: datasetId },
});

export default function KbChangesBanner({ datasetId, canWrite = true }) {
  const queryClient = useQueryClient();
  const key = ["kb-changes", datasetId];
  // The imports route refuses a kb_refresh preview (400) for a dataset
  // without the `context` and `citation` columns a knowledge-base row fills,
  // so only a dataset that has both is asked, on whichever tab the header
  // shows.
  const offered = prototypeImportOperationOffered();
  const { data: columns } = useDatasetColumnsLite(datasetId, {
    enabled: offered,
    meta: { errorHandled: true },
  });
  const canCite = ["context", "citation"].every((name) =>
    (columns ?? []).some((c) => c?.name === name),
  );
  const { data } = useQuery({
    queryKey: key,
    queryFn: () =>
      axios
        .post(IMPORTS_PATH, body(datasetId, "preview"))
        .then((r) => r?.data?.result),
    // The real imports writer does not implement in-place kb_refresh.
    enabled: Boolean(datasetId) && canCite && offered,
    staleTime: 0,
    meta: { errorHandled: true },
  });
  const regen = useMutation({
    mutationFn: () =>
      axios
        .post(IMPORTS_PATH, body(datasetId, "commit"))
        .then((r) => r?.data?.result),
    meta: { errorHandled: true },
    onSuccess: (res) => {
      const pending = toPendingOps(res.operations ?? [], {
        hint: res.description_hint,
      });
      const cs = useChangeSetStore.getState();
      pending.forEach((op) => cs.addOp(datasetId, op));
      enqueueSnackbar(
        `${res.description_hint} · pending changes; Save version keeps them`,
        { variant: "success" },
      );
      queryClient.invalidateQueries({ queryKey: key });
    },
    onError: (e) =>
      enqueueSnackbar(
        getRequestErrorMessage(e, "Couldn't regenerate the goldens."),
        {
          variant: "error",
        },
      ),
  });
  // A stale golden with a pending cell edit (a Regenerate not saved yet,
  // or a hand edit) counts as handled.
  const ops = useChangeSetStore((s) => s.sets?.[datasetId]?.ops);
  const pendingRows = useMemo(
    () =>
      new Set(
        (ops ?? [])
          .filter((o) => o.op === "update_cell" && o.row_id)
          .map((o) => o.row_id),
      ),
    [ops],
  );
  // The imports route answers a kb_refresh preview with the passages the
  // dataset does not cite yet (new rows to add, nothing rewritten).
  const add = useMutation({
    mutationFn: () =>
      axios
        .post(IMPORTS_PATH, {
          ...body(datasetId, "commit"),
          preview_id: data.preview_id,
          idempotency_key: crypto.randomUUID(),
        })
        .then((r) => r?.data?.result),
    meta: { errorHandled: true },
    onSuccess: () => {
      enqueueSnackbar(
        "Adding the new passages · they appear in the dataset when the import finishes",
        { variant: "success" },
      );
      queryClient.invalidateQueries({ queryKey: key });
    },
    onError: (e) =>
      enqueueSnackbar(
        getRequestErrorMessage(e, "Couldn't add the new passages."),
        { variant: "error" },
      ),
  });
  const newPassages = !data?.stale && data?.preview_id ? data.total ?? 0 : 0;
  const stale = (data?.stale ?? [])
    .map((s) => ({
      ...s,
      rows: s.rows.filter((r) => !pendingRows.has(r.row_id)),
    }))
    .filter((s) => s.rows.length);
  if (newPassages > 0) {
    return (
      <Stack
        direction="row"
        alignItems="center"
        gap={0.75}
        data-testid="kb-new-passages"
        sx={{
          px: 1,
          py: 0.25,
          borderRadius: 1,
          bgcolor: (t) => alpha(t.palette.warning.main, 0.12),
          flexShrink: 0,
        }}
      >
        <Iconify icon="mdi:book-alert-outline" width={16} />
        <Typography typography="s2" noWrap>
          {`Knowledge base has ${newPassages} ${newPassages === 1 ? "passage" : "passages"} this dataset doesn't cite yet`}
        </Typography>
        {canWrite ? (
          <Button
            size="small"
            variant="text"
            onClick={() => add.mutate()}
            disabled={add.isPending}
            data-testid="kb-add-new"
            sx={{ minWidth: 0, px: 0.75 }}
          >
            Add them
          </Button>
        ) : null}
      </Stack>
    );
  }
  if (!stale.length) return null;
  const count = stale.reduce((n, s) => n + s.rows.length, 0);
  const regenerable = stale.some((s) => s.rows.some((r) => r.new));
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={0.75}
      data-testid="kb-changes"
      sx={{
        px: 1,
        py: 0.25,
        borderRadius: 1,
        bgcolor: (t) => alpha(t.palette.warning.main, 0.12),
        flexShrink: 0,
      }}
    >
      <Iconify icon="mdi:book-alert-outline" width={16} />
      <Typography typography="s2" noWrap>
        {`${stale.map((s) => s.kb_name).join(", ")} changed · ${count} ${count === 1 ? "golden cites a changed passage" : "goldens cite changed passages"}`}
      </Typography>
      {canWrite && regenerable ? (
        <Button
          size="small"
          variant="text"
          onClick={() => regen.mutate()}
          disabled={regen.isPending}
          data-testid="kb-regenerate"
          sx={{ minWidth: 0, px: 0.75 }}
        >
          Regenerate
        </Button>
      ) : null}
    </Stack>
  );
}
KbChangesBanner.propTypes = {
  datasetId: PropTypes.string,
  canWrite: PropTypes.bool,
};

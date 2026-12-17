import React, { useEffect, useRef, useState } from "react";
import { isDevelopEndpointOffered } from "src/sections/develop-detail/DataTab/dataAccessGate";
import { datasetCaps } from "src/sections/develop/realBackendCaps";
import { useParams } from "react-router-dom";
import {
  Box,
  Button,
  Checkbox,
  Chip,
  FormControlLabel,
  Stack,
  Typography,
} from "@mui/material";
import axios, { endpoints } from "src/utils/axios";
import { notify } from "src/sections/common/ux/toast";
import { alpha } from "@mui/material/styles";
import ConfirmDialog from "src/sections/common/ux/ConfirmDialog";
import { latestOf, useDatasetVersions } from "src/api/develop/dataset-versions";
import { useDevelopDetailContext } from "../../Context/DevelopDetailContext";
import {
  createdColumnsText,
  dropCreatedColumnsByDefault,
  useChangeSet,
  useCreatedColumnsStore,
} from "./changeSetStore";
import { useOpenSaveVersion } from "./PendingChangesGate";
import {
  discardLossText,
  pendingCountsText,
  pendingTotal,
} from "./versionText";
import usePhone from "src/sections/common/ux/usePhone";
import { useVersionDialogs } from "./versionDialogsStore";
import { useHideFab } from "src/sections/common/ux/useFabGutter";
import KeyHintTooltip from "src/sections/common/ux/KeyHintTooltip";
import { columnLabel, editedColumnIds, gridApiOf } from "./changeLabels";
import { useBarNoteStore } from "./barNoteStore";
import Iconify from "src/components/iconify";

/** How long the bar shows an edit's note: as long as a toast stays. */
const NOTE_MS = 4000;

/**
 * PendingChangesBar (PRODUCT-SPEC §3.5): sticky under the grid while the
 * change-set has ops.
 *   ● Unsaved changes — 2 added · 5 edited · 1 deleted · 3 split changes
 *                                     [Discard] [Review & save version]
 * Discard confirms first. The change-set is pinned to the latest version at
 * its first op (the Save dialog's base version).
 */
const NO_COLS = [];

const PendingChangesBarInner = () => {
  const { dataset: datasetId } = useParams();
  const cs = useChangeSet(datasetId);
  const { data: versions } = useDatasetVersions(datasetId, {
    enabled:
      Boolean(datasetId && cs.hasPending) &&
      isDevelopEndpointOffered(endpoints?.develop?.versions?.list),
  });
  const latest = latestOf(versions);
  const openSave = useOpenSaveVersion(datasetId);
  const { refreshGrid, gridApi: gridRef } = useDevelopDetailContext();
  const [confirmDiscard, setConfirmDiscard] = useState(false);
  // the interface contract (DI-03 / DV-01): columns created with these changes (written at
  // once, not versioned) are disclosed; Discard offers to delete them,
  // ticked only when they all came from paste (the interface contract review).
  const createdCols = useCreatedColumnsStore(
    (s) => s.cols[datasetId] ?? NO_COLS,
  );
  const [dropCols, setDropCols] = useState(false);
  const openDiscard = () => {
    setDropCols(dropCreatedColumnsByDefault(createdCols));
    setConfirmDiscard(true);
  };
  const discardAll = async () => {
    const drop = dropCols ? createdCols : [];
    cs.discard();
    setConfirmDiscard(false);
    const gone = [];
    for (const c of drop) {
      try {
        // eslint-disable-next-line no-await-in-loop
        await axios.delete(endpoints.develop.deleteColumn(datasetId, c.id));
        gone.push(c);
      } catch {
        /* reported below */
      }
    }
    useCreatedColumnsStore.getState().clear(datasetId);
    if (drop.length)
      notify(
        gone.length === drop.length
          ? `Discarded · deleted ${createdColumnsText(gone)}`
          : `Discarded · couldn't delete ${createdColumnsText(
              drop.filter((c) => !gone.includes(c)),
            )}`,
        {
          key: "discard-columns",
          variant: gone.length === drop.length ? "success" : "error",
        },
      );
    refreshGrid?.();
  };

  const { hasPending, baseVersionId, setBaseVersion } = cs;
  // On a phone the bar spans the width, so the Falcon bubble would sit on
  // its buttons: the bubble steps aside while the bar shows.
  const phone = usePhone();
  const saveOpen = useVersionDialogs((s) => Boolean(s.save));
  useHideFab(phone && hasPending);
  // Step 18: on a phone the bar reads out an edit's note ("Image added ·
  // saved with the next version") in place of a toast stacked on it. It
  // takes notes while it is on the page and able to show (the first edit
  // shows it in the same tick), and each note for as long as a toast.
  const takesNotes = phone && !saveOpen;
  useEffect(() => {
    if (!takesNotes || !datasetId) return undefined;
    useBarNoteStore.getState().claim(datasetId);
    return () => {
      useBarNoteStore.getState().release(datasetId);
      const { bars, notes, clear } = useBarNoteStore.getState();
      if (!bars[datasetId] && notes[datasetId])
        clear(datasetId, notes[datasetId].seq);
    };
  }, [takesNotes, datasetId]);
  const note = useBarNoteStore((s) =>
    takesNotes ? s.notes[datasetId] ?? null : null,
  );
  useEffect(() => {
    if (!note) return undefined;
    const t = setTimeout(
      () => useBarNoteStore.getState().clear(datasetId, note.seq),
      NOTE_MS,
    );
    return () => clearTimeout(t);
  }, [note, datasetId]);
  useEffect(() => {
    if (hasPending && !baseVersionId && latest?.id) setBaseVersion(latest.id);
  }, [hasPending, baseVersionId, latest?.id, setBaseVersion]);

  // Toasts (Added a blank row · Undo, Discarded …) sit just above this
  // bar instead of covering Discard / Review & save (same as VerdictBar).
  const barRef = useRef(null);
  useEffect(() => {
    if (!hasPending) return undefined;
    const body = document.body;
    const sync = () => {
      const r = barRef.current?.getBoundingClientRect();
      if (!r || window.innerHeight - r.bottom > 24) {
        body.style.removeProperty("--fa-toast-offset");
        return;
      }
      const gap = Math.max(0, Math.round(window.innerHeight - r.top) + 4);
      body.style.setProperty("--fa-toast-offset", `${gap}px`);
    };
    // The bar lands at the bottom once the page settles (the Row view
    // opens in the same click): measure again after layout and on resizes.
    sync();
    const raf = requestAnimationFrame(sync);
    const t = setTimeout(sync, 300);
    const ro =
      typeof ResizeObserver !== "undefined" ? new ResizeObserver(sync) : null;
    if (ro && barRef.current) {
      ro.observe(barRef.current);
      ro.observe(body);
    }
    window.addEventListener("resize", sync);
    return () => {
      cancelAnimationFrame(raf);
      clearTimeout(t);
      ro?.disconnect();
      window.removeEventListener("resize", sync);
      body.style.removeProperty("--fa-toast-offset");
    };
  }, [hasPending]);

  // On a phone the Save version dialog covers the page; the bar under it
  // would only show through, so it steps aside while the dialog is open.
  if (!hasPending || (phone && saveOpen)) return null;
  const total = pendingTotal(cs.counts);
  // 390 px: which columns the edits are in, so the count matches the grid.
  const editedCols = phone ? editedColumnIds(cs.ops) : [];
  const editedApi = gridApiOf(gridRef);
  const base = versions?.find((v) => v.id === baseVersionId) ?? latest;

  return (
    <>
      <Box
        ref={barRef}
        sx={{
          position: "sticky",
          // Pinned to the bottom of the view at every width, so it stays in
          // sight while edits are pending even when the page scrolls or a
          // cell editor makes it taller.
          bottom: 0,
          zIndex: 2,
          display: "flex",
          justifyContent: "center",
          px: 1.5,
          pb: 1,
          // The bar takes its own room under the grid at every width (the
          // grid ends above it), so it does not cover the grid footer or the
          // last row. A sticky box cannot reach into the page's bottom
          // padding (the Falcon bubble's strip), so overlapping that strip
          // pulled it up over the footer. With nothing pending the bar
          // renders nothing and the grid keeps its full height.
          mt: 0.5,
        }}
      >
        <Box
          role="status"
          aria-label="Unsaved changes"
          // Toasts are lifted clear of the bar (toastPlacement), so they do
          // not cover Discard or Review & save version.
          data-toast-clear
          sx={{
            display: "inline-flex",
            alignItems: "center",
            gap: 1,
            maxWidth: "100%",
            ...(phone && { display: "flex", flexWrap: "wrap", width: "100%" }),
            pl: 1.5,
            pr: 0.75,
            py: 0.75,
            borderRadius: 1,
            border: "1px solid",
            borderColor: (t) => alpha(t.palette.amber[500], 0.45),
            // Opaque in both themes, so grid text and footers under the
            // sticky bar do not show through it. In dark mode the amber tint
            // is laid over the paper colour.
            bgcolor: (t) =>
              t.palette.mode === "dark"
                ? t.palette.background.paper
                : t.palette.warning.lighter,
            backgroundImage: (t) =>
              t.palette.mode === "dark"
                ? `linear-gradient(${alpha(t.palette.amber[500], 0.12)}, ${alpha(t.palette.amber[500], 0.12)})`
                : "none",
            boxShadow: (t) => t.customShadows?.z8 ?? t.shadows[2],
          }}
        >
          <Box
            sx={{
              width: 8,
              height: 8,
              borderRadius: "50%",
              bgcolor: "amber.500",
              flexShrink: 0,
            }}
          />
          {phone ? (
            <Typography
              typography="s1"
              fontWeight="fontWeightSemiBold"
              sx={{ flex: 1, minWidth: 0 }}
            >
              {`${total} unsaved change${total === 1 ? "" : "s"}`}
              {cs.counts.edited ? (
                <Box
                  component="span"
                  sx={{
                    color: "text.secondary",
                    fontWeight: "fontWeightRegular",
                  }}
                >
                  {` · ${cs.counts.edited} cell${cs.counts.edited === 1 ? "" : "s"} edited`}
                </Box>
              ) : null}
            </Typography>
          ) : (
            <>
              <Typography
                typography="s1"
                fontWeight="fontWeightSemiBold"
                noWrap
              >
                Unsaved changes
              </Typography>
              <Typography
                typography="s1"
                color="text.secondary"
                noWrap
                sx={{ minWidth: 0, mr: 1.5 }}
              >
                — {pendingCountsText(cs.counts)}
                {createdCols.length
                  ? ` · ${createdColumnsText(createdCols)} added now (not versioned)`
                  : ""}
                {base ? ` · on top of v${base.number}` : ""}
              </Typography>
            </>
          )}
          {note ? (
            <Box
              data-testid="pending-bar-note"
              sx={{
                flexBasis: "100%",
                display: "flex",
                alignItems: "center",
                gap: 0.5,
                minWidth: 0,
              }}
            >
              <Iconify
                icon="solar:check-circle-bold"
                width={16}
                sx={{ color: "success.main", flexShrink: 0 }}
              />
              <Typography typography="s2" color="text.primary">
                {note.text}
              </Typography>
            </Box>
          ) : null}
          {phone && editedCols.length > 0 ? (
            <Box
              sx={{
                flexBasis: "100%",
                display: "flex",
                flexWrap: "wrap",
                alignItems: "center",
                gap: 0.5,
              }}
            >
              <Typography typography="s2" color="text.secondary">
                {`${editedCols.length} column${editedCols.length === 1 ? "" : "s"} edited:`}
              </Typography>
              {editedCols.map((id) => {
                const name = columnLabel(id, { gridApi: editedApi });
                return (
                  <Chip
                    key={id}
                    size="small"
                    clickable
                    label={name}
                    onClick={() => editedApi?.ensureColumnVisible?.(id)}
                    sx={{ maxWidth: 140 }}
                  />
                );
              })}
            </Box>
          ) : null}
          {phone ? (
            <Box sx={{ flexBasis: "100%", height: 0 }} aria-hidden />
          ) : null}
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={openDiscard}
            sx={{
              flexShrink: 0,
              ...(phone && { flex: 1 }),
              bgcolor: "background.paper",
              "&:hover": { bgcolor: "background.paper" },
            }}
          >
            Discard
          </Button>
          <KeyHintTooltip
            title="Review the changes and save a new version"
            action="saveVersion"
          >
            <Button
              size="small"
              variant="contained"
              color="primary"
              onClick={() => openSave()}
              sx={{
                flexShrink: 0,
                whiteSpace: "nowrap",
                ...(phone && { flex: 1 }),
              }}
              data-testid="pending-save"
            >
              Review & save version
            </Button>
          </KeyHintTooltip>
        </Box>
      </Box>
      <ConfirmDialog
        open={confirmDiscard}
        onClose={() => setConfirmDiscard(false)}
        title={`Discard ${total} unsaved change${total === 1 ? "" : "s"}?`}
        body={
          <Stack gap={1}>
            <span>
              {discardLossText(cs.counts, base?.number ?? latest?.number)}
            </span>
            {createdCols.length ? (
              <FormControlLabel
                data-testid="discard-created-columns"
                control={
                  <Checkbox
                    size="small"
                    checked={dropCols}
                    onChange={(e) => setDropCols(e.target.checked)}
                  />
                }
                label={
                  <Typography typography="s2">
                    {`Also delete ${createdColumnsText(createdCols)}: ${
                      createdCols.length === 1 ? "it was" : "they were"
                    } added with these changes and ${
                      createdCols.length === 1 ? "is" : "are"
                    } not part of any version.`}
                  </Typography>
                }
              />
            ) : null}
          </Stack>
        }
        irreversible
        cancelLabel="Keep editing"
        confirmLabel="Discard changes"
        onConfirm={discardAll}
      />
    </>
  );
};

/**
 * L1 (the capability contract): not on the real backend, where it has nothing to hold: the grid writes at once there.
 */
const PendingChangesBar = () =>
  datasetCaps().pendingChanges ? <PendingChangesBarInner /> : null;

export default PendingChangesBar;

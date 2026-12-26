import React from "react";
import { endpoints } from "src/utils/axios";
import { isDevelopEndpointOffered } from "src/sections/develop-detail/DataTab/dataAccessGate";
import PropTypes from "prop-types";
import { Button, Typography } from "@mui/material";
import { create } from "src/utils/zustand";
import ConfirmDialog from "src/sections/common/ux/ConfirmDialog";
import { notify } from "src/sections/common/ux/toast";
import { fmtCount } from "src/sections/common/format/fmt";
import {
  useAsOfVersion,
  useSaveDatasetVersion,
  useVersionChanges,
} from "src/api/develop/dataset-versions";
import { useChangeSet } from "./changeSetStore";
import useVersionUrl from "./useVersionUrl";
import {
  RESTORE_BLOCKED_PENDING,
  restoreAsNewRowsText,
  restoreItems,
} from "./versionText";
import { typeChangeEmptiedText } from "../columnTypeText";

/** Which version `Restore as v7…` is confirming (one host per page). */
export const useRestoreDialog = create((set) => ({
  version: null,
  open: (version) => set({ version }),
  close: () => set({ version: null }),
}));

/**
 * `Restore as v7…` (RV#30): confirms with what changes against the latest
 * version, then saves a new version holding the old version's rows (N2
 * `restore_from`). Opened from a history entry, the as-of banner and ⌘K.
 */
const RestoreVersionDialog = ({ datasetId }) => {
  const version = useRestoreDialog((s) => s.version);
  const close = useRestoreDialog((s) => s.close);
  const history = useAsOfVersion(
    datasetId,
    ...(isDevelopEndpointOffered(endpoints?.develop?.versions?.list)
      ? []
      : [{ enabled: false }]),
  );
  const { latest } = history;
  const { viewVersion } = useVersionUrl();
  const cs = useChangeSet(datasetId);
  const historyPending = history.isLoading || history.isPlaceholderData;
  const historyLoading = historyPending || history.isFetching;
  // A known latest revision. A background refetch (the re-test poll, a focus
  // refetch) keeps the dialog as it is and only holds the confirm until the
  // refetch settles; a new latest id re-keys the comparison below.
  const historyKnown = Boolean(
    latest?.id &&
      !historyPending &&
      !history.isError &&
      history.isSuccess !== false,
  );
  const historyRefreshing = historyKnown && Boolean(history.isFetching);
  // Bind the comparison (and its cache key) to the same immutable base as the save.
  const since = useVersionChanges(datasetId, version?.id, {
    against: latest?.id,
    enabled:
      Boolean(version && historyKnown) &&
      isDevelopEndpointOffered(endpoints?.develop?.versions?.changes),
  });
  const save = useSaveDatasetVersion(datasetId);
  if (!version) return null;
  if (!historyKnown) {
    return (
      <ConfirmDialog
        open
        danger={false}
        title={`Restore v${version.number}?`}
        body={
          <>
            <span role="status">
              {historyLoading
                ? "Loading version history…"
                : "Couldn't load the latest version. Retry before restoring."}
            </span>
            {!historyLoading && (
              <Button
                size="small"
                color="inherit"
                onClick={() => history.refetch()}
                sx={{ display: "block", mt: 1 }}
              >
                Retry
              </Button>
            )}
          </>
        }
        confirmLabel="Restore as new version"
        confirmDisabled
        cancelLabel="Cancel"
        busy={save.isPending}
        onClose={close}
      />
    );
  }
  const next = latest.number + 1;
  const counts = since.data?.counts ?? null;
  const countsReady =
    counts &&
    ["added", "modified", "deleted"].every(
      (key) => Number.isSafeInteger(counts[key]) && counts[key] >= 0,
    );
  // A background refetch of the same base (focus, staleTime) keeps its counts
  // on screen and only holds the confirm, like a history refresh.
  const comparisonRefreshing = Boolean(
    countsReady &&
      since.isFetching &&
      !since.isPending &&
      !since.isLoading &&
      !since.isPlaceholderData &&
      !since.isError,
  );
  const comparisonLoading =
    since.isPending ||
    since.isLoading ||
    since.isPlaceholderData ||
    (since.isFetching && !comparisonRefreshing);
  const refreshing = historyRefreshing || comparisonRefreshing;
  const ready = Boolean(
    countsReady &&
      !comparisonLoading &&
      !since.isError &&
      !since.error &&
      since.isSuccess !== false,
  );
  const items = ready
    ? restoreItems(counts, version.number, since.data?.status_rows ?? [])
    : [];
  const nothing = ready && items.length === 0;
  // integration: rows deleted after the version come back as new rows (N2
  // restore_from); say so, and where to keep a row's id instead.
  const asNewRows =
    counts && !nothing ? restoreAsNewRowsText(counts, version.number) : null;
  const blocked = Boolean(nothing || cs.hasPending);
  // K4F merge (M12): a column type change (Force update) emptied values of
  // this version in every version; the restore cannot bring them back, so
  // the dialog does not claim that nothing leaves the history.
  const emptiedText =
    counts && !nothing
      ? typeChangeEmptiedText(
          since.data?.emptied_by_type_change,
          version.number,
        )
      : null;
  const historyText = emptiedText
    ? `v${latest.number} stays in the history, and experiments keep the version they ran on. ${emptiedText}`
    : `Nothing leaves the history: v${latest.number} stays, and experiments keep the version they ran on.`;

  const onConfirm = () => {
    // Guard the handler as well as the button (keyboard and stale callbacks).
    if (!ready || refreshing || save.isPending) return;
    if (blocked) {
      close();
      return;
    }
    save.mutate(
      {
        restore_from: version.id,
        base_version_id: latest.id,
        description: `Restored v${version.number}`,
      },
      {
        onSuccess: (res) => {
          close();
          viewVersion(null);
          notify(
            `Saved v${res?.version?.number ?? next} · the rows of v${version.number}`,
            { key: "version-restore", variant: "success" },
          );
        },
        onError: (e) =>
          notify(e?.result ?? e?.message ?? "Couldn't restore the version", {
            key: "version-restore",
            variant: "error",
          }),
      },
    );
  };

  return (
    <ConfirmDialog
      open
      danger={false}
      busy={save.isPending}
      confirmDisabled={!ready || refreshing}
      title={`Restore v${version.number} as v${next}?`}
      confirmLabel={blocked ? "OK" : `Restore as v${next}`}
      cancelLabel="Cancel"
      items={items}
      body={
        <Typography component="div" typography="s1" color="text.secondary">
          {!ready
            ? comparisonLoading
              ? "Counting changes…"
              : "Couldn't load the changes. Retry before restoring this version."
            : nothing
              ? `v${version.number} already matches v${latest.number}. There is nothing to restore.`
              : cs.hasPending
                ? RESTORE_BLOCKED_PENDING
                : `v${next} becomes the latest version, with the ${fmtCount(
                    version.row_count,
                    "row",
                  )} of v${version.number}. ${historyText}${
                    asNewRows ? "" : ` Compared with v${latest.number}:`
                  }`}
          {/* integration review: the new-rows note sits before "Compared with
              vN:", which leads straight into its list. */}
          {!ready && !comparisonLoading && (
            <Button
              size="small"
              color="inherit"
              onClick={() => since.refetch()}
              sx={{ mt: 1 }}
            >
              Retry
            </Button>
          )}
          {ready && asNewRows && !cs.hasPending && !nothing ? (
            <>
              <Typography
                component="span"
                display="block"
                typography="s2"
                color="text.secondary"
                data-testid="restore-version-new-rows"
                sx={{ mt: 1 }}
              >
                {asNewRows}
              </Typography>
              <Typography
                component="span"
                display="block"
                typography="s1"
                color="text.secondary"
                sx={{ mt: 1 }}
              >
                {`Compared with v${latest.number}:`}
              </Typography>
            </>
          ) : null}
        </Typography>
      }
      onConfirm={onConfirm}
      onClose={close}
    />
  );
};

RestoreVersionDialog.propTypes = { datasetId: PropTypes.string };

export default RestoreVersionDialog;

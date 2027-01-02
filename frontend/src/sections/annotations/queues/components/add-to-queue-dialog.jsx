import PropTypes from "prop-types";
import {
  useState,
  useMemo,
  useRef,
  useEffect,
  useCallback,
  useId,
} from "react";
import { enqueueSnackbar } from "notistack";
import {
  Box,
  Button,
  CircularProgress,
  Divider,
  IconButton,
  InputAdornment,
  MenuItem,
  MenuList,
  Popover,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { ConfirmDialog } from "src/components/custom-dialog";
import {
  useAnnotationQueuesList,
  useAddQueueItems,
} from "src/api/annotation-queues/annotation-queues";
import CreateQueueDrawer from "../create-queue-drawer";
import { canViewerAddItemsToQueue, isPairwiseQueue } from "../constants";
import { formatAddItemError } from "../items/add-items-results";
import ConfirmPairDialog from "../items/confirm-pair-dialog";
import { toPairSource } from "../items/pair-sources";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";

const PAGE_SIZE = 8;
const PAIR_NEEDS_TWO = "Pairwise. Select exactly two to add a pair.";

AddToQueueDialog.propTypes = {
  anchorEl: PropTypes.any,
  onClose: PropTypes.func.isRequired,
  sourceType: PropTypes.string.isRequired,
  // In manual mode these are the selected IDs. In filter mode they carry
  // the *excluded* (deselected) IDs — the backend subtracts them from the
  // filter match set.
  sourceIds: PropTypes.array,
  onSuccess: PropTypes.func,
  itemName: PropTypes.string,
  // Filter mode resolves the matching set server-side. Manual CH-native adds
  // also pass projectId so the existing resolver stays tenant-scoped and can
  // reject ambiguous bare span IDs.
  selectionMode: PropTypes.oneOf(["manual", "filter"]),
  filter: PropTypes.array,
  projectId: PropTypes.string,
  // Set to true when the selection came from the voice/simulator grid,
  // so the backend resolver applies list_voice_calls constraints
  // (has_conversation_root, voice system metrics). Without this the
  // resolver would return the project's full trace set.
  isVoiceCall: PropTypes.bool,
  // Voice/simulator projects only — mirrors the grid toolbar toggle. When
  // true, the resolver excludes VAPI simulator calls so the queue receives
  // the same set the grid shows.
  removeSimulationCalls: PropTypes.bool,
  requireConfirmation: PropTypes.bool,
  maxItems: PropTypes.number,
  itemMetadata: PropTypes.object,
};

export default function AddToQueueDialog({
  anchorEl,
  onClose,
  sourceType,
  sourceIds = [],
  onSuccess,
  itemName,
  selectionMode = "manual",
  filter = null,
  projectId = null,
  isVoiceCall = false,
  removeSimulationCalls = false,
  requireConfirmation = false,
  maxItems,
  itemMetadata = null,
}) {
  const open = Boolean(anchorEl);
  // Both a new queue and new items need workspace write access, whatever the
  // role in the queue.
  const { role } = useAuthContext();
  const canWrite = role
    ? Boolean(RolePermission.DATASETS[PERMISSIONS.CREATE][role])
    : true;
  const [searchQuery, setSearchQuery] = useState("");
  const [focusIndex, setFocusIndex] = useState(0);
  const [page, setPage] = useState(0);
  const [createDrawerOpen, setCreateDrawerOpen] = useState(false);
  const [confirmation, setConfirmation] = useState(null);
  const [pairQueue, setPairQueue] = useState(null);
  // A pairwise queue takes the selection as one pair, so it must be two rows
  // that were picked one by one.
  const isPairSelection = selectionMode !== "filter" && sourceIds.length === 2;
  // "Create new queue" takes the place of the list until this dialog closes.
  const [isCreatePath, setIsCreatePath] = useState(false);
  const hasCreatedRef = useRef(false);
  const searchRef = useRef(null);
  const titleId = `add-to-queue-title-${useId().replace(/:/g, "")}`;

  const { data: queuesData, isLoading: queuesLoading } =
    useAnnotationQueuesList(
      { limit: 100, ...(searchQuery && { search: searchQuery }) },
      { enabled: open, fetchAllPages: true },
    );
  const { mutate: addItems, isPending } = useAddQueueItems();

  const queues = useMemo(() => {
    const all = queuesData?.results || [];
    return all
      .filter((q) => q.status !== "completed" && canViewerAddItemsToQueue(q))
      .sort((a, b) => a.name.localeCompare(b.name));
  }, [queuesData]);

  const totalPages = Math.ceil(queues.length / PAGE_SIZE);
  const pagedQueues = useMemo(
    () => queues.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE),
    [queues, page],
  );

  // Reset state when popover opens
  useEffect(() => {
    if (open) {
      setSearchQuery("");
      setFocusIndex(0);
      setPage(0);
      setIsCreatePath(false);
      setTimeout(() => searchRef.current?.focus(), 50);
    }
  }, [open]);

  // Reset page & focus when search changes
  useEffect(() => {
    setPage(0);
    setFocusIndex(0);
  }, [searchQuery]);

  const showAddResult = useCallback(
    (queue, data) => {
      const result = data?.data?.result || data?.data;
      const added = result?.added || 0;
      const duplicates = result?.duplicates || 0;
      const errors = Array.isArray(result?.errors) ? result.errors : [];
      const label = itemName || "Item";
      const plural = (n, s = "s") => (n === 1 ? "" : s);
      if (result?.incompleteScan) {
        const details = [
          `${added} ${label.toLowerCase()}${plural(added)} added to ${queue.name}`,
        ];
        if (duplicates) details.push(`${duplicates} already in queue`);
        if (errors.length) details.push(errors[0]);
        enqueueSnackbar(
          `${details.join(" · ")}. The scan didn't finish. Narrow the time range or refine your filters and try again.`,
          { variant: "warning" },
        );
        return;
      }
      if (result?.limited) {
        enqueueSnackbar(
          `Reached the limit of ${maxItems.toLocaleString()} matching items. Narrow your filters to check for more.`,
          { variant: "info" },
        );
      }
      const firstError = formatAddItemError(errors[0]);
      if (added === 0 && duplicates === 0 && errors.length > 0) {
        // Backend returned 200 but resolution failed — surface the
        // real reason instead of pretending the add succeeded.
        enqueueSnackbar(`Couldn't add to ${queue.name}: ${firstError}`, {
          variant: "error",
        });
      } else if (added === 0 && duplicates > 0) {
        // Nothing added — everything was already there.
        enqueueSnackbar(
          duplicates === 1
            ? `${label} already in ${queue.name}`
            : `All ${duplicates} ${label.toLowerCase()}s already in ${queue.name}`,
          { variant: "info" },
        );
      } else if (added > 0 && (duplicates > 0 || errors.length > 0)) {
        const details = [];
        if (duplicates > 0) details.push(`${duplicates} already in queue`);
        if (errors.length > 0 && firstError) details.push(firstError);
        enqueueSnackbar(
          `${added} ${label.toLowerCase()}${plural(added)} added to ${queue.name} · ${details.join(" · ")}`,
          { variant: "info" },
        );
      } else if (added === 0) {
        // Nothing added and no duplicates or errors reported — don't
        // claim success.
        enqueueSnackbar(
          `Couldn't add ${label.toLowerCase()} to ${queue.name}`,
          {
            variant: "error",
          },
        );
      } else {
        enqueueSnackbar(
          added === 1
            ? `${label} added to ${queue.name}`
            : `${added} ${label.toLowerCase()}s added to ${queue.name}`,
          { variant: "success" },
        );
      }
    },
    [itemName, maxItems],
  );

  const handleSelect = useCallback(
    (queue, confirmed = false) => {
      if (isPending || !canWrite) return;
      if (isPairwiseQueue(queue)) {
        // The pair dialog shows A and B, which also confirms the choice.
        if (isPairSelection) setPairQueue(queue);
        return;
      }
      if (requireConfirmation && !confirmed) {
        setConfirmation(queue);
        return;
      }
      const isFilterMode = selectionMode === "filter";
      if (!isFilterMode && sourceIds.length === 0) return;

      const mutationArgs = isFilterMode
        ? {
            queueId: queue.id,
            selection: {
              mode: "filter",
              source_type: sourceType,
              project_id: projectId,
              filter: filter || [],
              exclude_ids: sourceIds,
              is_voice_call: !!isVoiceCall,
              remove_simulation_calls: !!removeSimulationCalls,
            },
          }
        : {
            queueId: queue.id,
            items: sourceIds.map((id) => ({
              source_type: sourceType,
              source_id: id,
              ...(itemMetadata ? { metadata: itemMetadata } : {}),
            })),
            ...(projectId ? { project_id: projectId } : {}),
          };

      if (maxItems) mutationArgs.maxItems = maxItems;
      addItems(mutationArgs, {
        onSuccess: (data) => {
          setConfirmation(null);
          showAddResult(queue, data);
          // Keep the selection and exclusions available while the user refines it.
          if (!data?.data?.result?.incompleteScan) onSuccess?.();
          onClose();
        },
      });
    },
    [
      isPending,
      canWrite,
      isPairSelection,
      requireConfirmation,
      maxItems,
      sourceIds,
      sourceType,
      selectionMode,
      filter,
      projectId,
      isVoiceCall,
      removeSimulationCalls,
      itemMetadata,
      addItems,
      showAddResult,
      onSuccess,
      onClose,
    ],
  );

  const handleKeyDown = useCallback(
    (e) => {
      switch (e.key) {
        case "ArrowDown":
          e.preventDefault();
          setFocusIndex((prev) =>
            prev < pagedQueues.length - 1 ? prev + 1 : prev,
          );
          break;
        case "ArrowUp":
          e.preventDefault();
          setFocusIndex((prev) => (prev > 0 ? prev - 1 : 0));
          break;
        case "Enter":
          e.preventDefault();
          if (pagedQueues[focusIndex]) handleSelect(pagedQueues[focusIndex]);
          break;
        default:
          break;
      }
    },
    [pagedQueues, focusIndex, handleSelect],
  );

  const count =
    selectionMode === "filter"
      ? `up to ${(maxItems || 1000).toLocaleString()}`
      : sourceIds.length.toLocaleString();

  return (
    <>
      <ConfirmDialog
        open={Boolean(confirmation)}
        title={`Add ${count} items to ${confirmation?.name || "queue"}?`}
        content={
          selectionMode === "filter"
            ? "Uses the current filters and exclusions. Existing queue items are skipped; narrow filters to add more."
            : "Existing queue items are skipped."
        }
        closeDisabled={isPending}
        onClose={() => {
          if (isPending) return;
          setConfirmation(null);
          if (isCreatePath) onClose();
        }}
        action={
          <Button
            variant="contained"
            disabled={isPending}
            onClick={() => handleSelect(confirmation, true)}
          >
            Confirm add
          </Button>
        }
      />
      {pairQueue && isPairSelection && (
        <ConfirmPairDialog
          queueId={pairQueue.id}
          queueName={pairQueue.name}
          sources={sourceIds.map((sourceId) =>
            toPairSource({ sourceType, sourceId, projectId }),
          )}
          onAdded={() => {
            setPairQueue(null);
            onSuccess?.();
            onClose();
          }}
          onClose={() => {
            setPairQueue(null);
            if (isCreatePath) onClose();
          }}
        />
      )}
      <Popover
        open={open && !confirmation && !pairQueue && !isCreatePath}
        anchorEl={anchorEl}
        onClose={onClose}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{
          paper: {
            role: "dialog",
            "aria-labelledby": titleId,
            sx: {
              width: 320,
              maxWidth: "calc(100vw - 32px)",
              mt: 0.5,
              borderRadius: "6px",
            },
          },
        }}
      >
        {/* Header: a title and a close button. It sits outside the list's
            key handler so Enter on Close closes instead of adding. */}
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 1,
            pl: 1.5,
            pr: 0.5,
            pt: 0.5,
          }}
        >
          <Typography
            id={titleId}
            component="h2"
            sx={{
              fontSize: 12,
              fontWeight: 600,
              color: "text.primary",
              textTransform: "none",
              letterSpacing: 0,
            }}
          >
            Annotation Queues
          </Typography>
          <IconButton
            size="small"
            aria-label="Close annotation queues"
            onClick={onClose}
          >
            <Iconify icon="solar:close-linear" width={14} />
          </IconButton>
        </Box>
        <Box sx={{ p: 1, pt: 0 }} onKeyDown={handleKeyDown}>
          {/* Search */}
          <TextField
            inputRef={searchRef}
            size="small"
            fullWidth
            placeholder="Search queues..."
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            sx={{ mt: 0.5, mb: 0.5 }}
            InputProps={{
              startAdornment: (
                <InputAdornment position="start">
                  <Iconify
                    icon="solar:magnifier-linear"
                    width={14}
                    sx={{ color: "text.disabled" }}
                  />
                </InputAdornment>
              ),
              sx: { fontSize: 11, height: 32 },
            }}
          />

          {/* Queue list */}
          {queuesLoading ? (
            <Box sx={{ display: "flex", justifyContent: "center", py: 3 }}>
              <CircularProgress size={20} />
            </Box>
          ) : pagedQueues.length === 0 ? (
            <Typography
              variant="body2"
              color="text.secondary"
              sx={{ py: 2, textAlign: "center", fontSize: 11 }}
            >
              {searchQuery ? "No queues match" : "No queues found"}
            </Typography>
          ) : (
            <MenuList dense sx={{ py: 0.5 }}>
              {pagedQueues.map((queue, idx) => (
                <MenuItem
                  key={queue.id}
                  selected={idx === focusIndex}
                  disabled={
                    isPending ||
                    !canWrite ||
                    (isPairwiseQueue(queue) && !isPairSelection)
                  }
                  onClick={() => handleSelect(queue)}
                  onMouseEnter={() => setFocusIndex(idx)}
                  sx={{
                    py: 0.5,
                    px: 0.5,
                    borderRadius: "4px",
                  }}
                >
                  {isPairwiseQueue(queue) ? (
                    <Box sx={{ minWidth: 0 }}>
                      {queue.name}
                      <Typography
                        variant="caption"
                        color="text.secondary"
                        sx={{ display: "block", whiteSpace: "normal" }}
                      >
                        {isPairSelection
                          ? "Pairwise. Adds the two as one pair."
                          : PAIR_NEEDS_TWO}
                      </Typography>
                    </Box>
                  ) : (
                    queue.name
                  )}
                </MenuItem>
              ))}
            </MenuList>
          )}

          {/* Pagination */}
          {totalPages > 1 && (
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                px: 0.5,
                py: 0.25,
              }}
            >
              <IconButton
                size="small"
                disabled={page === 0}
                onClick={() => {
                  setPage((p) => p - 1);
                  setFocusIndex(0);
                }}
              >
                <Iconify icon="solar:alt-arrow-left-linear" width={18} />
              </IconButton>
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ fontSize: 11 }}
              >
                {page + 1} / {totalPages}
              </Typography>
              <IconButton
                size="small"
                disabled={page >= totalPages - 1}
                onClick={() => {
                  setPage((p) => p + 1);
                  setFocusIndex(0);
                }}
              >
                <Iconify icon="solar:alt-arrow-right-linear" width={18} />
              </IconButton>
            </Box>
          )}

          {/* Footer actions */}
          <Divider sx={{ my: 0.5 }} />
          {!canWrite && (
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ display: "block", px: 0.5, py: 0.5 }}
            >
              Viewers can&apos;t create queues or add items to them. Ask a
              workspace admin for Member access.
            </Typography>
          )}
          <MenuItem
            dense
            disabled={!canWrite}
            onClick={() => {
              // Not closed yet: some screens drop this dialog, and the drawer
              // and the selection with it, as soon as it closes.
              hasCreatedRef.current = false;
              setIsCreatePath(true);
              setCreateDrawerOpen(true);
            }}
            sx={{
              gap: 0.5,
              py: 0.5,
              px: 0.5,
              borderRadius: "4px",
            }}
          >
            <Iconify icon="solar:add-linear" width={18} />
            Create new queue
          </MenuItem>
          <Divider sx={{ my: 0.5 }} />
          <MenuItem
            dense
            component="a"
            href="/dashboard/annotations/queues"
            target="_blank"
            rel="noopener"
            onClick={onClose}
            sx={{
              gap: 0.5,
              py: 0.5,
              px: 0.5,
              borderRadius: "4px",
            }}
          >
            <Iconify icon="solar:arrow-right-up-linear" width={18} />
            Manage queues
          </MenuItem>
        </Box>
      </Popover>

      {/* Inline create queue drawer */}
      <CreateQueueDrawer
        open={createDrawerOpen}
        onClose={() => {
          setCreateDrawerOpen(false);
          if (!hasCreatedRef.current) onClose();
        }}
        onCreated={(queue) => {
          if (!queue?.id) return;
          hasCreatedRef.current = true;
          if (isPairwiseQueue(queue)) {
            setCreateDrawerOpen(false);
            if (isPairSelection) {
              setPairQueue(queue);
              return;
            }
            enqueueSnackbar(
              `${queue.name} was created. It takes pairs: select exactly two to add one.`,
              { variant: "info" },
            );
            onClose();
            return;
          }
          if (requireConfirmation) {
            setCreateDrawerOpen(false);
            setConfirmation(queue);
            return;
          }
          const isFilterMode = selectionMode === "filter";
          if (!isFilterMode && sourceIds.length === 0) {
            onClose();
            return;
          }

          const mutationArgs = isFilterMode
            ? {
                queueId: queue.id,
                selection: {
                  mode: "filter",
                  source_type: sourceType,
                  project_id: projectId,
                  filter: filter || [],
                  exclude_ids: sourceIds,
                  is_voice_call: !!isVoiceCall,
                  remove_simulation_calls: !!removeSimulationCalls,
                },
              }
            : {
                queueId: queue.id,
                items: sourceIds.map((id) => ({
                  source_type: sourceType,
                  source_id: id,
                  ...(itemMetadata ? { metadata: itemMetadata } : {}),
                })),
                ...(projectId ? { project_id: projectId } : {}),
              };

          addItems(mutationArgs, {
            onSuccess: (data) => {
              showAddResult(queue, data);
              setCreateDrawerOpen(false);
              onSuccess?.();
              onClose();
            },
            // The add reports its own error; the selection stays for a retry.
            onError: () => onClose(),
          });
        }}
      />
    </>
  );
}

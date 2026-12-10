import React, { useState, useCallback, useRef } from "react";
import PropTypes from "prop-types";
import { Box, Popover, Stack, Typography } from "@mui/material";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { enqueueSnackbar } from "notistack";
import { normalizeTags } from "./tagUtils";
import { traceTagsBody } from "./traceTagPayload";
import TagChip from "./TagChip";
import TagInput from "./TagInput";

// Bulk callers pass no currentTags. A fresh `[]` default would be a new
// dependency on every render, so the reset effect below would set state and
// re-render forever while the popover is open.
const NO_TAGS = [];

const AddTagsPopover = ({
  anchorEl,
  open,
  onClose,
  onCloseSettled,
  traceId,
  spanId,
  projectId,
  bulkItems,
  currentTags = NO_TAGS,
  tagsKnown = true,
  onSuccess,
}) => {
  const items = Array.isArray(bulkItems) ? bulkItems : [];
  // Only the grid's bulk action passes bulkItems, with no traceId or
  // currentTags, so any selection (one row included) takes the bulk path.
  const isBulk = items.length > 0;
  const itemsLabel = `${items.length} ${items.length === 1 ? "item" : "items"}`;
  // Span tags are stored as objects, colours included. Trace tags are stored
  // as names only, so a colour picked for one would not be saved.
  const isSpanEdit = !isBulk && Boolean(spanId);
  // A single-item save replaces the stored list with `tags`, so it waits
  // until the caller has read that list.
  const canSave = isBulk || tagsKnown;

  const [tags, setTags] = useState(() =>
    isBulk ? [] : normalizeTags(currentTags),
  );
  const queryClient = useQueryClient();
  // Saves still in flight, so a list reload after close can wait for them.
  const pendingSaves = useRef(new Set());

  React.useEffect(() => {
    if (open) setTags(isBulk ? [] : normalizeTags(currentTags));
  }, [open, currentTags, isBulk]);

  const patchTrace = (id, newTags, tagsProjectId) =>
    axios.patch(
      apiPath("/tracer/trace/{id}/tags/", { id }),
      traceTagsBody(newTags, tagsProjectId),
    );

  const patchSpan = (id, newTags) =>
    axios.post(apiPath("/tracer/observation-span/update-tags/"), {
      span_id: id,
      tags: newTags,
    });

  const { mutateAsync: saveTags, isPending } = useMutation({
    mutationFn: (newTags) => {
      if (isBulk) {
        // Merge with each item's existing tags to avoid overwriting.
        // Backend PATCH replaces tags[], so we compute the full set here.
        return Promise.all(
          items.map((item) => {
            const existing = normalizeTags(item.currentTags || []);
            const merged = [...existing];
            newTags.forEach((t) => {
              if (!merged.some((e) => e.name === t.name)) merged.push(t);
            });
            return item.type === "span"
              ? patchSpan(item.id, merged)
              : patchTrace(item.id, merged, item.projectId);
          }),
        );
      }
      if (spanId) {
        return patchSpan(spanId, newTags);
      }
      return patchTrace(traceId, newTags, projectId);
    },
    onSuccess: () => {
      enqueueSnackbar(
        isBulk ? `Tags applied to ${itemsLabel}` : "Tags updated",
        { variant: "success" },
      );
      // Refreshes the trace-detail drawer. The LLM tracing grid is AG-Grid
      // server-side (not React Query), so it relies on onCloseSettled instead.
      queryClient.invalidateQueries({ queryKey: ["trace-detail"] });
      onSuccess?.();
    },
    onError: () => {
      if (!isBulk) setTags(normalizeTags(currentTags));
      enqueueSnackbar("Failed to update tags", { variant: "error" });
    },
  });

  const persist = useCallback(
    (nextTags) => {
      if (!canSave) return;
      setTags(nextTags);
      // onError reports a failure; the tracked promise only marks the end.
      const save = saveTags(nextTags).catch(() => {});
      pendingSaves.current.add(save);
      save.then(() => pendingSaves.current.delete(save));
    },
    [canSave, saveTags],
  );

  const handleClose = useCallback(
    (...args) => {
      onClose?.(...args);
      if (!onCloseSettled) return;
      // A list read that starts before a save lands would cache the old
      // rows again, so the caller's reload waits for every save started
      // here, even when the popover is closed first.
      const settled = onCloseSettled;
      Promise.all([...pendingSaves.current]).then(() => settled());
    },
    [onClose, onCloseSettled],
  );

  const handleAdd = useCallback(
    (newTag) => {
      if (tags.some((t) => t.name === newTag.name)) return;
      persist([...tags, newTag]);
    },
    [tags, persist],
  );

  const handleRemove = useCallback(
    (idx) => persist(tags.filter((_, i) => i !== idx)),
    [tags, persist],
  );

  const handleColorChange = useCallback(
    (idx, color) =>
      persist(tags.map((t, i) => (i === idx ? { ...t, color } : t))),
    [tags, persist],
  );

  const handleRename = useCallback(
    (idx, newName) => {
      if (tags.some((t, i) => i !== idx && t.name === newName)) return;
      persist(tags.map((t, i) => (i === idx ? { ...t, name: newName } : t)));
    },
    [tags, persist],
  );

  let hint = "Tags will be added to every selected item";
  if (!isBulk) {
    if (!canSave) hint = "Loading the current tags…";
    else if (isSpanEdit) {
      hint = "Double-click name to rename · Click dot to change color";
    } else hint = "Double-click name to rename";
  }

  return (
    <Popover
      open={open}
      anchorEl={anchorEl}
      onClose={handleClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
      transformOrigin={{ vertical: "top", horizontal: "right" }}
      slotProps={{ paper: { sx: { width: 320, p: 1.5, mt: 0.5 } } }}
    >
      <Typography sx={{ fontSize: 12, fontWeight: 600, mb: 1 }}>
        {isBulk ? `Add tags to ${itemsLabel}` : "Tags"}
      </Typography>

      {!isBulk && tags.length > 0 && (
        <Stack direction="row" sx={{ flexWrap: "wrap", gap: 0.5, mb: 1.5 }}>
          {tags.map((tag, idx) => (
            <TagChip
              key={`${tag.name}-${idx}`}
              name={tag.name}
              color={tag.color}
              readOnly={!canSave}
              onRemove={() => handleRemove(idx)}
              onColorChange={
                isSpanEdit ? (c) => handleColorChange(idx, c) : undefined
              }
              onRename={(n) => handleRename(idx, n)}
            />
          ))}
        </Stack>
      )}

      <TagInput
        onAdd={handleAdd}
        existingNames={tags.map((t) => t.name)}
        disabled={isPending || !canSave}
      />

      <Typography sx={{ fontSize: 12, color: "text.disabled", mt: 0.75 }}>
        {hint}
      </Typography>
    </Popover>
  );
};

AddTagsPopover.propTypes = {
  anchorEl: PropTypes.any,
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  // Called once after the popover closes and every save it started has
  // settled, e.g. to reload a list that shows the saved tags.
  onCloseSettled: PropTypes.func,
  traceId: PropTypes.string,
  spanId: PropTypes.string,
  // Project the trace's current tags were read from; scopes the trace write.
  projectId: PropTypes.string,
  bulkItems: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string.isRequired,
      type: PropTypes.oneOf(["trace", "span"]).isRequired,
      currentTags: PropTypes.array,
      projectId: PropTypes.string,
    }),
  ),
  currentTags: PropTypes.array,
  // False while a single item's stored tags are unknown; saving is disabled.
  tagsKnown: PropTypes.bool,
  onSuccess: PropTypes.func,
};

export default React.memo(AddTagsPopover);

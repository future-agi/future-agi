import {
  Box,
  Button,
  ButtonBase,
  Checkbox,
  Chip,
  Divider,
  IconButton,
  Popover,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import React, {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import Iconify from "src/components/iconify";
import { useStockDensity } from "src/theme/stock-density";
import { getTagColor } from "./tagColors";

// Below this width a list cell cannot fit a readable chip next to "+K" and
// the chevron, so it shows a count instead.
const NARROW_TRIGGER_WIDTH = 88;

const countLabel = (count) => (count === 1 ? "1 tag" : `${count} tags`);

const PAUSED_TEXT = {
  loading: "Loading tags… editing paused",
  unavailable: "Tags unavailable. Editing paused.",
  stale: "Couldn't refresh tags. Editing paused.",
};

export function TagChip({ tag, truncate = false }) {
  const color = getTagColor(tag);
  return (
    <Chip
      label={tag}
      size="small"
      sx={{
        color,
        bgcolor: `${color}14`,
        border: `1px solid ${color}30`,
        pointerEvents: "none",
        ...(truncate && {
          minWidth: 0,
          "& .MuiChip-label": {
            minWidth: 0,
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          },
        }),
      }}
    />
  );
}

TagChip.propTypes = {
  tag: PropTypes.string.isRequired,
  truncate: PropTypes.bool,
};

const TagPicker = ({
  tags,
  knownTags = [],
  onChange,
  onOpen,
  knownError = false,
  knownFetching = false,
  onRetryKnown,
  disabled = false,
  disabledReason = "",
  shown = 2,
  maxTagLength,
  variant = "picker",
  projectName,
  status = "ready",
  onRetryTags,
  tagsFetching = false,
  onEditEnd,
  emptyLabel = "",
}) => {
  const [anchorEl, setAnchorEl] = useState(null);
  const stock = useStockDensity();
  const iconSm = stock ? 14 : 13;
  const [search, setSearch] = useState("");
  const [newTagInput, setNewTagInput] = useState("");
  const [mode, setMode] = useState("edit");
  const [narrow, setNarrow] = useState(false);
  const triggerRef = useRef(null);
  const editButtonRef = useRef(null);
  const closeButtonRef = useRef(null);
  const focusAfterBack = useRef(false);
  const titleId = useId();

  // The list cell is compact and opens a read-only view first; the default
  // picker opens straight into the editor.
  const listCell = variant === "list";
  // Edits build on the tags shown, so they wait until those are known and
  // current. Controls stay focusable and say why.
  const paused = status !== "ready";

  const toggleTag = useCallback(
    (tag) => {
      if (paused) return;
      onChange(
        tags.includes(tag) ? tags.filter((t) => t !== tag) : [...tags, tag],
      );
    },
    [tags, onChange, paused],
  );

  const newTagTooLong =
    maxTagLength != null && newTagInput.trim().length > maxTagLength;

  const handleNewTag = useCallback(() => {
    if (paused) return;
    const tag = newTagInput.trim();
    if (!tag || newTagTooLong) return;
    if (!tags.includes(tag)) onChange([...tags, tag]);
    setNewTagInput("");
  }, [newTagInput, newTagTooLong, tags, onChange, paused]);

  useEffect(() => {
    const el = triggerRef.current;
    if (!listCell || !el || typeof ResizeObserver === "undefined") {
      return undefined;
    }
    const observer = new ResizeObserver((entries) => {
      const width = entries[0]?.contentRect?.width;
      if (typeof width === "number") setNarrow(width < NARROW_TRIGGER_WIDTH);
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, [listCell]);

  // "Back to tags" returns focus to "Edit tags", or to Close when editing
  // is paused.
  useEffect(() => {
    if (mode !== "inspect" || !focusAfterBack.current) return;
    focusAfterBack.current = false;
    (paused ? closeButtonRef : editButtonRef).current?.focus();
  }, [mode, paused]);

  const availableTags = useMemo(() => {
    const combined = new Set([...knownTags, ...tags]);
    const q = search.toLowerCase();
    return Array.from(combined)
      .filter((t) => !q || t.toLowerCase().includes(q))
      .sort();
  }, [knownTags, tags, search]);

  const open = (event) => {
    event.stopPropagation();
    if (disabled) return;
    setAnchorEl(event.currentTarget);
    if (listCell) {
      // Read-only first: no suggestions read and no write until "Edit tags".
      setMode("inspect");
    } else {
      onOpen?.();
    }
  };

  const close = () => {
    setAnchorEl(null);
    setSearch("");
    setNewTagInput("");
    if (listCell) onEditEnd?.();
  };

  const startEditing = () => {
    if (paused) return;
    setMode("edit");
    onOpen?.();
  };

  const backToTags = () => {
    onEditEnd?.();
    focusAfterBack.current = true;
    setSearch("");
    setNewTagInput("");
    setMode("inspect");
  };

  let countText = countLabel(tags.length);
  if (status === "loading") countText = "loading";
  if (status === "unavailable") countText = "tags unavailable";
  let triggerLabel = "Edit tags";
  if (listCell) {
    triggerLabel = projectName
      ? `View tags for project ${projectName}, ${countText}`
      : `View tags, ${countText}`;
  } else if (projectName) {
    triggerLabel = `Edit tags for project ${projectName}, ${countText}`;
  }
  if (status === "stale") triggerLabel += " (couldn't refresh)";

  const chevron = (
    <Iconify
      icon="solar:alt-arrow-down-linear"
      width={iconSm}
      sx={{ color: "text.disabled", ml: "auto", flexShrink: 0 }}
    />
  );
  const cellText = (text) => (
    <Typography
      noWrap
      sx={{ typography: "s1", color: "text.disabled", minWidth: 0 }}
    >
      {text}
    </Typography>
  );

  // One preview chip and the exact count of the rest; a plain count when
  // the cell is too narrow for a readable chip.
  const renderListCell = () => {
    if (status === "loading") return cellText("Loading");
    if (status === "unavailable") {
      return (
        <>
          {cellText("Tags unavailable")}
          {chevron}
        </>
      );
    }
    let summary;
    if (tags.length === 0) {
      summary = cellText("No tags");
    } else if (narrow) {
      summary = cellText(countLabel(tags.length));
    } else {
      summary = (
        <>
          <TagChip tag={tags[0]} truncate />
          {tags.length > 1 && (
            <Typography
              sx={{ typography: "s1", color: "text.disabled", flexShrink: 0 }}
            >
              +{tags.length - 1}
            </Typography>
          )}
        </>
      );
    }
    return (
      <>
        {summary}
        {status === "stale" && (
          <Box
            component="span"
            title="Couldn't refresh tags"
            sx={{ display: "flex", color: "warning.main", flexShrink: 0 }}
          >
            <Iconify icon="solar:danger-triangle-linear" width={iconSm} />
          </Box>
        )}
        {chevron}
      </>
    );
  };

  const closeButton = (
    <IconButton
      ref={closeButtonRef}
      size="small"
      aria-label="Close"
      onClick={close}
    >
      <Iconify icon="mdi:close" width={16} />
    </IconButton>
  );

  const tagsAlert = (status === "unavailable" || status === "stale") && (
    <Box
      role="alert"
      sx={{
        px: 1.5,
        py: 0.75,
        typography: "s1",
        color: "warning.main",
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        gap: 1,
      }}
    >
      {status === "stale"
        ? "Couldn't refresh tags. Showing the last known tags."
        : "Tags unavailable."}
      {onRetryTags && (
        <Button
          size="small"
          disabled={tagsFetching}
          onClick={() => onRetryTags()}
        >
          Retry
        </Button>
      )}
    </Box>
  );

  const pausedLine = paused && (
    <Typography
      role="status"
      sx={{ px: 1, pt: 0.5, typography: "s1", color: "text.secondary" }}
    >
      {PAUSED_TEXT[status]}
    </Typography>
  );

  return (
    <>
      <Tooltip arrow title={disabled ? disabledReason : ""}>
        <Box
          ref={triggerRef}
          role="button"
          // A disabled list cell stays focusable so its state can be read;
          // the default picker keeps a disabled trigger out of the tab order.
          tabIndex={disabled && !listCell ? -1 : 0}
          aria-label={triggerLabel}
          aria-haspopup="dialog"
          aria-expanded={Boolean(anchorEl)}
          aria-disabled={disabled}
          onClick={open}
          onKeyDown={(event) => {
            if (event.key === "Enter" || event.key === " ") {
              // Space would otherwise scroll the page, even when disabled.
              event.preventDefault();
              open(event);
            }
          }}
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 0.5,
            overflow: "hidden",
            width: "100%",
            minWidth: 0,
            cursor: disabled ? "default" : "pointer",
            borderRadius: "4px",
            px: 0.5,
            py: 0.25,
            "&:hover": disabled ? {} : { bgcolor: "action.hover" },
            "&:focus-visible": {
              outline: (theme) => `2px solid ${theme.palette.primary.main}`,
              outlineOffset: 1,
            },
          }}
        >
          {listCell ? (
            renderListCell()
          ) : tags.length > 0 ? (
            <>
              {tags.slice(0, shown).map((tag) => (
                <TagChip key={tag} tag={tag} />
              ))}
              {tags.length > shown && (
                <Typography sx={{ typography: "s1", color: "text.disabled" }}>
                  +{tags.length - shown}
                </Typography>
              )}
              {!disabled && (
                <Iconify
                  icon="solar:alt-arrow-down-linear"
                  width={iconSm}
                  sx={{ color: "text.disabled", ml: "auto", flexShrink: 0 }}
                />
              )}
            </>
          ) : emptyLabel && !disabled ? (
            <Box
              sx={{
                display: "inline-flex",
                alignItems: "center",
                gap: 0.5,
                px: 1,
                py: 0.25,
                borderRadius: "6px",
                border: "1px solid",
                borderColor: "divider",
                color: "text.primary",
                typography: "s3",
                fontWeight: "fontWeightMedium",
              }}
            >
              <Iconify icon="solar:add-linear" width={iconSm} />
              <span>{emptyLabel}</span>
            </Box>
          ) : (
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                color: "text.disabled",
              }}
            >
              <Iconify icon="solar:add-square-linear" width={stock ? 20 : 18} />
            </Box>
          )}
        </Box>
      </Tooltip>

      <Popover
        open={Boolean(anchorEl)}
        anchorEl={anchorEl}
        onClose={close}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        slotProps={{
          paper: {
            role: "dialog",
            "aria-labelledby": titleId,
            sx: { width: 240, borderRadius: "8px", overflow: "hidden" },
            onClick: (e) => e.stopPropagation(),
          },
        }}
      >
        {listCell && mode === "inspect" ? (
          <>
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 0.5,
                p: 1.5,
                pb: 0.5,
              }}
            >
              <Typography
                id={titleId}
                sx={{ typography: "s1", fontWeight: 600, flex: 1 }}
              >
                {status === "loading" || status === "unavailable"
                  ? "Tags"
                  : `Tags (${tags.length})`}
              </Typography>
              {closeButton}
            </Box>
            {tagsAlert}
            <Box
              component="ul"
              sx={{
                maxHeight: 220,
                overflow: "auto",
                listStyle: "none",
                m: 0,
                px: 1.5,
                py: 0.5,
              }}
            >
              {tags.map((tag) => (
                <Typography
                  component="li"
                  key={tag}
                  sx={{
                    typography: "s1",
                    fontWeight: 500,
                    color: getTagColor(tag),
                    overflowWrap: "anywhere",
                    userSelect: "text",
                    py: 0.25,
                  }}
                >
                  {tag}
                </Typography>
              ))}
            </Box>
            {tags.length === 0 && !paused && (
              <Typography
                sx={{ px: 1.5, typography: "s1", color: "text.disabled" }}
              >
                No tags yet
              </Typography>
            )}
            <Divider sx={{ mt: 0.5 }} />
            <Box sx={{ p: 1 }}>
              <Button
                ref={editButtonRef}
                size="small"
                aria-disabled={paused || undefined}
                onClick={startEditing}
                startIcon={<Iconify icon="solar:pen-linear" width={iconSm} />}
              >
                {tags.length > 0 ? "Edit tags" : "Add tags"}
              </Button>
              {pausedLine}
            </Box>
          </>
        ) : (
          <>
            <Box sx={{ p: 1.5, pb: 1 }}>
              <Box
                sx={{ display: "flex", alignItems: "center", gap: 0.5, mb: 1 }}
              >
                {listCell && (
                  <Button
                    size="small"
                    onClick={backToTags}
                    startIcon={
                      <Iconify
                        icon="solar:alt-arrow-left-linear"
                        width={iconSm}
                      />
                    }
                  >
                    Back to tags
                  </Button>
                )}
                <Typography
                  id={titleId}
                  sx={{ typography: "s1", fontWeight: 600, flex: 1 }}
                >
                  Tags
                </Typography>
                {listCell && closeButton}
              </Box>
              <TextField
                size="small"
                fullWidth
                placeholder="Search tags"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                autoFocus
                InputProps={{
                  startAdornment: (
                    <Iconify
                      icon="solar:magnifier-linear"
                      width={stock ? 16 : 14}
                      sx={{ color: "text.disabled", mr: 0.5 }}
                    />
                  ),
                  sx: { typography: "s1", height: 32, borderRadius: "6px" },
                }}
              />
            </Box>
            {tagsAlert}

            <Box sx={{ maxHeight: 200, overflow: "auto", px: 0.5 }}>
              {availableTags.map((tag) => (
                <ButtonBase
                  component="div"
                  key={tag}
                  onClick={() => toggleTag(tag)}
                  aria-disabled={paused || undefined}
                  sx={{
                    justifyContent: "flex-start",
                    textAlign: "left",
                    display: "flex",
                    alignItems: "center",
                    gap: 0.5,
                    px: 1,
                    py: 0.25,
                    cursor: paused ? "default" : "pointer",
                    borderRadius: "4px",
                    "&:hover": { bgcolor: "action.hover" },
                  }}
                >
                  <Checkbox
                    size="small"
                    checked={tags.includes(tag)}
                    tabIndex={-1}
                    inputProps={{ "aria-label": tag }}
                    sx={{
                      p: 0.25,
                      "& .MuiSvgIcon-root": { fontSize: stock ? 16 : 14 },
                    }}
                  />
                  {/* The checkbox already names the row; hidden here so the
                      tag is not announced twice. */}
                  <Typography
                    aria-hidden
                    sx={{
                      typography: "s1",
                      fontWeight: 500,
                      color: getTagColor(tag),
                    }}
                  >
                    {tag}
                  </Typography>
                </ButtonBase>
              ))}
              {knownError && (
                <Box
                  role="alert"
                  sx={{
                    px: 1,
                    py: 0.75,
                    typography: "s1",
                    color: "warning.main",
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 1,
                  }}
                >
                  Tag suggestions unavailable.
                  <Button
                    size="small"
                    disabled={knownFetching}
                    onClick={() => onRetryKnown?.()}
                  >
                    Retry
                  </Button>
                </Box>
              )}
              {availableTags.length === 0 && !knownError && (
                <Typography
                  sx={{
                    px: 1,
                    py: 1,
                    typography: "s1",
                    color: "text.disabled",
                    textAlign: "center",
                  }}
                >
                  No tags found
                </Typography>
              )}
            </Box>

            <Divider sx={{ mt: 0.5 }} />

            <Box sx={{ p: 1 }}>
              <TextField
                size="small"
                fullWidth
                placeholder="Type new tag and press Enter"
                value={newTagInput}
                onChange={(e) => setNewTagInput(e.target.value)}
                error={newTagTooLong}
                helperText={
                  newTagTooLong
                    ? `A tag can be at most ${maxTagLength} characters`
                    : undefined
                }
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    e.stopPropagation();
                    handleNewTag();
                  }
                }}
                InputProps={{
                  readOnly: paused,
                  startAdornment: (
                    <Iconify
                      icon="solar:add-linear"
                      width={iconSm}
                      sx={{ color: "primary.main", mr: 0.5 }}
                    />
                  ),
                  sx: { typography: "s1", height: 32, borderRadius: "6px" },
                }}
              />
              {pausedLine}
            </Box>
          </>
        )}
      </Popover>
    </>
  );
};

TagPicker.propTypes = {
  tags: PropTypes.arrayOf(PropTypes.string).isRequired,
  knownTags: PropTypes.arrayOf(PropTypes.string),
  onChange: PropTypes.func.isRequired,
  onOpen: PropTypes.func,
  knownError: PropTypes.bool,
  knownFetching: PropTypes.bool,
  onRetryKnown: PropTypes.func,
  disabled: PropTypes.bool,
  disabledReason: PropTypes.string,
  shown: PropTypes.number,
  maxTagLength: PropTypes.number,
  // "list": one preview chip, read-only view first; onOpen then fires when
  // the editor is shown, not when the popover opens.
  variant: PropTypes.oneOf(["picker", "list"]),
  projectName: PropTypes.string,
  // Whether the tags shown are known and current; anything but "ready"
  // pauses edits.
  status: PropTypes.oneOf(["ready", "loading", "unavailable", "stale"]),
  onRetryTags: PropTypes.func,
  tagsFetching: PropTypes.bool,
  // List only: the editor was left (Back to tags or close), so the caller
  // can stop loading suggestions.
  onEditEnd: PropTypes.func,
  emptyLabel: PropTypes.string,
};

export default TagPicker;

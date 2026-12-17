import {
  Box,
  Chip,
  IconButton,
  Slide,
  Tooltip,
  Typography,
  useTheme,
  Button,
} from "@mui/material";
import PropTypes from "prop-types";
import React, { useCallback, useMemo, useState } from "react";
import Editor from "@monaco-editor/react";
import { useQueryClient } from "@tanstack/react-query";
import { DataTable, DataTablePagination } from "src/components/data-table";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import Iconify from "src/components/iconify";
import { useDebounce } from "src/hooks/use-debounce";
import AddEvalsFeedbackDrawer from "src/sections/evals/EvalDetails/EvalsFeedback/AddEvalsFeedbackDrawer";
import EmptyState from "src/sections/common/ux/EmptyState";
import {
  feedbackEditBlockedReason,
  feedbackEvalExplanation,
  feedbackNote,
} from "src/sections/evals/EvalDetails/EvalsFeedback/feedbackConstant";
import { useAuthContext } from "src/auth/hooks";

import { normalizeEvalCellValue } from "src/sections/develop-detail/DataTab/common";
import { useEvalFeedbackList } from "../hooks/useEvalFeedback";
import { isEditableElement } from "src/utils/keyboardUtils";
import { useEvalDrawerSuppressEscape } from "src/pages/dashboard/evals/evalDrawerContext";

const displayFeedbackValue = (raw) => {
  const normalized = normalizeEvalCellValue(raw);
  return Array.isArray(normalized)
    ? normalized.map((v) => String(v)).join(", ")
    : String(normalized ?? "");
};

// The label the table and the detail panel show; search matches it too.
const feedbackLabel = (raw) => {
  const normalized = typeof raw === "string" ? raw.toLowerCase() : raw;
  if (normalized === "passed") return "Correct";
  if (normalized === "failed") return "Incorrect";
  return displayFeedbackValue(raw);
};

// ── Columns ──
const useColumns = () =>
  useMemo(
    () => [
      {
        id: "indicator",
        accessorKey: "value",
        header: "",
        size: 4,
        enableSorting: false,
        cell: ({ getValue }) => {
          const v = getValue();
          const color =
            v === "passed"
              ? "status.success.solid"
              : v === "failed"
                ? "status.danger.solid"
                : "status.neutral.solid";
          return (
            <Box
              sx={{
                width: 3,
                height: 28,
                borderRadius: 1,
                backgroundColor: color,
              }}
            />
          );
        },
      },
      {
        id: "value",
        accessorKey: "value",
        header: "Feedback",
        size: 110,
        enableSorting: false,
        cell: ({ getValue }) => {
          const v = getValue();
          const normalized = typeof v === "string" ? v.toLowerCase() : v;
          const isPassed = normalized === "passed";
          const isFailed = normalized === "failed";
          const label = feedbackLabel(v);
          return (
            <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
              <Iconify
                icon={
                  isPassed
                    ? "solar:like-bold"
                    : isFailed
                      ? "solar:dislike-bold"
                      : "solar:chat-round-line-linear"
                }
                width={14}
                sx={{
                  color: isPassed
                    ? "status.success.fg"
                    : isFailed
                      ? "status.danger.fg"
                      : "text.secondary",
                }}
              />
              <Typography
                variant="body2"
                sx={{
                  fontSize: "12px",
                  color: isPassed
                    ? "status.success.fg"
                    : isFailed
                      ? "status.danger.fg"
                      : "text.secondary",
                }}
              >
                {label}
              </Typography>
            </Box>
          );
        },
      },
      {
        id: "explanation",
        accessorKey: "explanation",
        header: "Improvement Note",
        meta: { flex: 2 },
        minSize: 200,
        enableSorting: false,
        cell: ({ row }) => (
          <Typography
            variant="body2"
            noWrap
            sx={{
              fontSize: "12px",
              color: "text.secondary",
              fontStyle: "italic",
            }}
          >
            {feedbackNote(row.original) || "—"}
          </Typography>
        ),
      },
      {
        id: "action_type",
        accessorKey: "action_type",
        header: "Action",
        size: 120,
        enableSorting: false,
        cell: ({ getValue }) => {
          const v = getValue();
          if (!v) return null;
          return (
            <Typography
              variant="body2"
              noWrap
              sx={{ fontSize: "12px", color: "text.tertiary" }}
            >
              {v === "retune"
                ? "Re-tune"
                : v === "recalculate"
                  ? "Re-calculate"
                  : v}
            </Typography>
          );
        },
      },
      {
        id: "source",
        accessorKey: "source",
        header: "Source",
        size: 100,
        enableSorting: false,
        cell: ({ getValue }) => {
          const v = getValue();
          if (!v) return null;
          const label =
            v === "eval_playground"
              ? "Playground"
              : v === "dataset"
                ? "Dataset"
                : v;
          return (
            <Typography
              variant="body2"
              noWrap
              sx={{ fontSize: "12px", color: "text.tertiary" }}
            >
              {label}
            </Typography>
          );
        },
      },
      {
        id: "user_name",
        accessorKey: "user_name",
        header: "By",
        size: 120,
        enableSorting: false,
        cell: ({ getValue }) => (
          <Typography
            variant="body2"
            noWrap
            sx={{ fontSize: "12px", color: "text.secondary" }}
          >
            {getValue() || "—"}
          </Typography>
        ),
      },
      {
        id: "created_at",
        accessorKey: "created_at",
        header: "Date",
        size: 140,
        enableSorting: false,
        cell: ({ getValue }) => {
          const v = getValue();
          if (!v) return null;
          const d = new Date(v);
          return (
            <Typography
              variant="body2"
              noWrap
              sx={{ fontSize: "12px", color: "text.disabled" }}
            >
              {d.toLocaleDateString(undefined, {
                month: "short",
                day: "numeric",
              })}
              ,{" "}
              {d.toLocaleTimeString(undefined, {
                hour: "2-digit",
                minute: "2-digit",
              })}
            </Typography>
          );
        },
      },
    ],
    [],
  );

// ── Main ──
const EvalFeedbackTab = ({ templateId }) => {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  const queryClient = useQueryClient();
  const { user } = useAuthContext();
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(25);
  const [searchQuery, setSearchQuery] = useState("");
  const [detailIndex, setDetailIndex] = useState(null);
  const [feedbackEditOpen, setFeedbackEditOpen] = useState(false);
  const debouncedSearch = useDebounce(searchQuery.trim(), 400);

  const { data, isLoading, isFetching } = useEvalFeedbackList(templateId, {
    page,
    pageSize,
  });
  const items = useMemo(() => data?.items || [], [data?.items]);
  const total = data?.total || 0;

  // Clearing the field shows every row at once; typing still waits for the
  // debounce.
  const activeSearch = searchQuery.trim() ? debouncedSearch : "";

  // Search covers the loaded page only (the field says so).
  const filteredItems = useMemo(() => {
    if (!activeSearch) return items;
    const q = activeSearch.toLowerCase();
    return items.filter(
      (f) =>
        feedbackLabel(f.value).toLowerCase().includes(q) ||
        f.value?.toLowerCase().includes(q) ||
        feedbackNote(f).toLowerCase().includes(q) ||
        f.user_name?.toLowerCase().includes(q),
    );
  }, [items, activeSearch]);
  const noPageMatches =
    Boolean(activeSearch) && items.length > 0 && filteredItems.length === 0;

  const columns = useColumns();
  const handleRowClick = useCallback(
    (row) => {
      const idx = filteredItems.findIndex((f) => f.id === row.id);
      setDetailIndex(idx >= 0 ? idx : 0);
    },
    [filteredItems],
  );

  const detailRow = detailIndex !== null ? filteredItems[detailIndex] : null;
  const editBlockedReason = feedbackEditBlockedReason(detailRow, user?.id);

  const handleFeedbackSubmitted = useCallback(() => {
    queryClient.invalidateQueries({
      queryKey: ["evals", "feedback-list", templateId],
    });
  }, [queryClient, templateId]);

  useEvalDrawerSuppressEscape(detailIndex !== null);

  // j/k navigation
  React.useEffect(() => {
    if (detailIndex === null) return;
    const handler = (e) => {
      if (e.repeat) return;
      if (e.defaultPrevented) return;
      if (isEditableElement(e)) return;
      if (feedbackEditOpen) return;
      if (e.key === "k") {
        e.preventDefault();
        setDetailIndex((i) => Math.max(0, (i ?? 0) - 1));
      } else if (e.key === "j") {
        e.preventDefault();
        setDetailIndex((i) => Math.min(filteredItems.length - 1, (i ?? 0) + 1));
      } else if (e.key === "Escape") {
        e.preventDefault();
        setDetailIndex(null);
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [detailIndex, feedbackEditOpen, filteredItems.length]);

  return (
    <Box sx={{ display: "flex", height: "100%", minHeight: 0 }}>
      {/* Main table */}
      <Box
        sx={{
          flex: 1,
          display: "flex",
          flexDirection: "column",
          minHeight: 0,
          minWidth: 0,
        }}
      >
        <Box
          sx={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            mb: 1,
            flexShrink: 0,
          }}
        >
          <Typography variant="body2" fontWeight={600}>
            Feedback History
            <Typography
              component="span"
              variant="caption"
              color="text.secondary"
              sx={{ ml: 1 }}
            >
              Newest first
            </Typography>
            {isFetching && (
              <Typography
                component="span"
                variant="caption"
                color="text.disabled"
                sx={{ ml: 1 }}
              >
                Updating...
              </Typography>
            )}
          </Typography>
          <Box sx={{ width: 200 }}>
            <FormSearchField
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="Search this page"
              inputProps={{ "aria-label": "Search this page" }}
              size="small"
            />
          </Box>
        </Box>

        <Box sx={{ flex: 1, minHeight: 0 }}>
          <DataTable
            columns={columns}
            data={filteredItems}
            isLoading={isLoading && !data}
            rowCount={total}
            onRowClick={handleRowClick}
            emptyMessage="No feedback submitted yet"
            emptyContent={
              noPageMatches ? (
                <EmptyState
                  compact
                  icon="solar:magnifer-linear"
                  title={`No feedback on this page matches "${activeSearch}"`}
                  body="Search looks at this page only. Clear the search or go to another page."
                  actions={[
                    {
                      label: "Clear search",
                      onClick: () => setSearchQuery(""),
                    },
                  ]}
                />
              ) : undefined
            }
          />
        </Box>

        <Box sx={{ flexShrink: 0 }}>
          <DataTablePagination
            page={page}
            pageSize={pageSize}
            total={total}
            onPageChange={setPage}
            onPageSizeChange={(s) => {
              setPageSize(s);
              setPage(0);
            }}
          />
        </Box>
      </Box>

      {/* Side panel */}
      <Slide
        direction="left"
        in={detailIndex !== null}
        mountOnEnter
        unmountOnExit
      >
        <Box
          sx={{
            width: 400,
            flexShrink: 0,
            borderLeft: "1px solid",
            borderColor: "divider",
            display: "flex",
            flexDirection: "column",
            height: "100%",
            backgroundColor: "background.paper",
          }}
        >
          {/* Header */}
          <Box
            sx={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
              px: 1.5,
              py: 1,
              borderBottom: "1px solid",
              borderColor: "divider",
              flexShrink: 0,
            }}
          >
            <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
              <Tooltip title="Previous (k)">
                <span>
                  <IconButton
                    size="small"
                    disabled={detailIndex === 0}
                    onClick={() =>
                      setDetailIndex((i) => Math.max(0, (i ?? 0) - 1))
                    }
                  >
                    <Iconify icon="solar:arrow-up-linear" width={16} />
                  </IconButton>
                </span>
              </Tooltip>
              <Tooltip title="Next (j)">
                <span>
                  <IconButton
                    size="small"
                    disabled={detailIndex >= filteredItems.length - 1}
                    onClick={() =>
                      setDetailIndex((i) =>
                        Math.min(filteredItems.length - 1, (i ?? 0) + 1),
                      )
                    }
                  >
                    <Iconify icon="solar:arrow-down-linear" width={16} />
                  </IconButton>
                </span>
              </Tooltip>
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ ml: 0.5 }}
              >
                {detailIndex !== null
                  ? `${detailIndex + 1} / ${filteredItems.length}`
                  : ""}
              </Typography>
              <Box sx={{ display: "flex", gap: 0.25, ml: 0.5 }}>
                <Box
                  sx={{
                    px: 0.5,
                    py: 0.125,
                    borderRadius: "4px",
                    fontSize: "12px",
                    fontFamily: "monospace",
                    border: "1px solid",
                    borderColor: "divider",
                    color: "text.disabled",
                    lineHeight: 1.4,
                  }}
                >
                  k
                </Box>
                <Box
                  sx={{
                    px: 0.5,
                    py: 0.125,
                    borderRadius: "4px",
                    fontSize: "12px",
                    fontFamily: "monospace",
                    border: "1px solid",
                    borderColor: "divider",
                    color: "text.disabled",
                    lineHeight: 1.4,
                  }}
                >
                  j
                </Box>
              </Box>
            </Box>
            <IconButton
              size="small"
              aria-label="Close feedback details"
              onClick={() => setDetailIndex(null)}
            >
              <Iconify icon="solar:close-linear" width={16} />
            </IconButton>
          </Box>

          {/* Content */}
          {detailRow &&
            (() => {
              const detailValue =
                typeof detailRow.value === "string"
                  ? detailRow.value.toLowerCase()
                  : detailRow.value;
              const detailIsPassed = detailValue === "passed";
              const detailIsFailed = detailValue === "failed";
              const detailLabel = feedbackLabel(detailRow.value);
              const detailNote = feedbackNote(detailRow);
              return (
                <Box
                  sx={{
                    flex: 1,
                    minHeight: 0,
                    overflow: "auto",
                    px: 1.5,
                    py: 1,
                  }}
                >
                  {/* Feedback value */}
                  <Box
                    sx={{
                      display: "flex",
                      alignItems: "center",
                      gap: 1,
                      mb: 2,
                    }}
                  >
                    <Iconify
                      icon={
                        detailIsPassed
                          ? "solar:like-bold"
                          : detailIsFailed
                            ? "solar:dislike-bold"
                            : "solar:chat-round-line-linear"
                      }
                      width={20}
                      sx={{
                        color: detailIsPassed
                          ? "status.success.fg"
                          : detailIsFailed
                            ? "status.danger.fg"
                            : "text.secondary",
                      }}
                    />
                    <Chip
                      label={detailLabel}
                      size="small"
                      color={
                        detailIsPassed
                          ? "success"
                          : detailIsFailed
                            ? "error"
                            : "default"
                      }
                      variant={
                        detailIsPassed || detailIsFailed ? "filled" : "outlined"
                      }
                    />
                    {detailRow.action_type && (
                      <Chip
                        label={
                          detailRow.action_type === "retune"
                            ? "Re-tune"
                            : "Re-calculate"
                        }
                        size="small"
                        variant="outlined"
                      />
                    )}
                  </Box>

                  {/* Improvement note */}
                  {detailNote && (
                    <Box sx={{ mb: 2 }}>
                      <Typography
                        variant="caption"
                        fontWeight={600}
                        sx={{ mb: 0.5, display: "block" }}
                      >
                        Improvement Note
                      </Typography>
                      <Typography
                        variant="body2"
                        sx={{
                          fontSize: "12px",
                          color: "text.secondary",
                          lineHeight: 1.6,
                          whiteSpace: "pre-wrap",
                        }}
                      >
                        {detailNote}
                      </Typography>
                    </Box>
                  )}

                  {/* Meta */}
                  <Box
                    sx={{
                      display: "flex",
                      flexDirection: "column",
                      gap: 0.5,
                      mb: 2,
                    }}
                  >
                    {detailRow.user_name && (
                      <Box sx={{ display: "flex", gap: 1 }}>
                        <Typography
                          variant="caption"
                          color="text.secondary"
                          sx={{ width: 60 }}
                        >
                          By
                        </Typography>
                        <Typography variant="caption">
                          {detailRow.user_name}
                        </Typography>
                      </Box>
                    )}
                    {detailRow.source && (
                      <Box sx={{ display: "flex", gap: 1 }}>
                        <Typography
                          variant="caption"
                          color="text.secondary"
                          sx={{ width: 60 }}
                        >
                          Source
                        </Typography>
                        <Typography variant="caption">
                          {detailRow.source === "eval_playground"
                            ? "Playground"
                            : detailRow.source}
                        </Typography>
                      </Box>
                    )}
                    {detailRow.created_at && (
                      <Box sx={{ display: "flex", gap: 1 }}>
                        <Typography
                          variant="caption"
                          color="text.secondary"
                          sx={{ width: 60 }}
                        >
                          Date
                        </Typography>
                        <Typography variant="caption">
                          {new Date(detailRow.created_at).toLocaleString()}
                        </Typography>
                      </Box>
                    )}
                    {detailRow.source_id && (
                      <Box sx={{ display: "flex", gap: 1 }}>
                        <Typography
                          variant="caption"
                          color="text.secondary"
                          sx={{ width: 60 }}
                        >
                          Log ID
                        </Typography>
                        <Typography
                          variant="caption"
                          sx={{ fontFamily: "monospace", fontSize: "12px" }}
                        >
                          {detailRow.source_id}
                        </Typography>
                      </Box>
                    )}
                  </Box>

                  {/* Edit button */}
                  <Button
                    variant="outlined"
                    size="small"
                    fullWidth
                    disabled={Boolean(editBlockedReason)}
                    aria-describedby={
                      editBlockedReason ? "feedback-edit-blocked" : undefined
                    }
                    onClick={() => setFeedbackEditOpen(true)}
                    sx={{ gap: 1, color: "text.primary" }}
                  >
                    <Iconify
                      icon="solar:pen-linear"
                      width={14}
                      sx={{
                        color: editBlockedReason
                          ? "text.disabled"
                          : "primary.main",
                      }}
                    />
                    Edit Feedback
                  </Button>
                  {editBlockedReason && (
                    <Typography
                      id="feedback-edit-blocked"
                      variant="caption"
                      color="text.secondary"
                      sx={{ display: "block", mt: 0.5 }}
                    >
                      {editBlockedReason}
                    </Typography>
                  )}

                  {/* Raw JSON */}
                  <Box sx={{ mt: 2 }}>
                    <Typography
                      variant="caption"
                      fontWeight={600}
                      sx={{ mb: 0.5, display: "block" }}
                    >
                      Raw Data
                    </Typography>
                    <Box
                      sx={{
                        height: 200,
                        borderRadius: "6px",
                        overflow: "hidden",
                        border: "1px solid",
                        borderColor: "divider",
                      }}
                    >
                      <Editor
                        key={detailRow.id}
                        height="100%"
                        language="json"
                        value={JSON.stringify(detailRow, null, 2)}
                        theme={isDark ? "vs-dark" : "vs"}
                        options={{
                          readOnly: true,
                          minimap: { enabled: false },
                          fontSize: 12,
                          fontFamily: "'Fira Code', Menlo, monospace",
                          lineNumbers: "off",
                          scrollBeyondLastLine: false,
                          automaticLayout: true,
                          wordWrap: "on",
                          folding: true,
                          padding: { top: 4 },
                          renderLineHighlight: "none",
                          domReadOnly: true,
                        }}
                      />
                    </Box>
                  </Box>
                </Box>
              );
            })()}

          {/* Edit feedback drawer */}
          {detailRow && (
            <AddEvalsFeedbackDrawer
              open={feedbackEditOpen && !editBlockedReason}
              onClose={(submitted) => {
                setFeedbackEditOpen(false);
                if (submitted) handleFeedbackSubmitted();
              }}
              selectedAddFeedback={{ id: detailRow.source_id || detailRow.id }}
              output={{ reason: feedbackEvalExplanation(detailRow) }}
              evalsId={templateId}
              existingFeedback={detailRow}
            />
          )}
        </Box>
      </Slide>
    </Box>
  );
};

EvalFeedbackTab.propTypes = {
  templateId: PropTypes.string.isRequired,
};

export default EvalFeedbackTab;

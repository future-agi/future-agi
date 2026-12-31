import {
  Box,
  Button,
  Checkbox,
  Chip,
  CircularProgress,
  IconButton,
  InputAdornment,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TableSortLabel,
  Typography,
  Tooltip,
  Avatar,
  Skeleton,
  Collapse,
  ButtonBase,
  useTheme,
} from "@mui/material";
// date-fns available if needed for timestamps
import React, { useCallback, useEffect, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import Iconify from "src/components/iconify";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import { DataTablePagination } from "src/components/data-table";
import EvalTypeBadge from "src/sections/evals/components/EvalTypeBadge";
import TypeBadge from "src/sections/evals/components/TypeBadge";
import VersionBadge from "src/sections/evals/components/VersionBadge";
import {
  getEvalCode,
  getEvalCodeLanguage,
  normalizeEvalPickerEval,
} from "./evalPickerValue";
import EvalFilterPanel from "src/sections/evals/components/EvalFilterPanel";
import { EVAL_TAGS } from "src/sections/evals/constant";
import PropTypes from "prop-types";
import { evalDetailQuery } from "src/sections/evals/hooks/useEvalDetail";
import { useEvalPickerData } from "./hooks/useEvalPickerData";
import { useEvalPickerContext } from "./context/EvalPickerContext";
import { useCompositeDetail } from "src/sections/evals/hooks/useCompositeEval";
import { usesWeights } from "src/sections/common/EvalTypes/compositeModel";
import {
  OWN_PAGE_EVAL_TYPES,
  typedEvalLabel,
} from "src/sections/common/EvalTypes/typedEvalTypes";
import TypedEvalPickerSummary from "src/sections/common/EvalTypes/TypedEvalPickerSummary";
import { isSurfaceShown } from "src/launch/launchSwitch";

function getInitials(name) {
  if (!name) return "?";
  const parts = name.trim().split(/\s+/);
  if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase();
  return name.slice(0, 2).toUpperCase();
}

// Phone layout of the evaluation table: the widths of the columns with a
// fixed width (expand, Add, Type, Eval Type, Output, Created By), the
// multi-select checkbox column, and the least room the name keeps.
const PHONE_FIXED_COLS_WIDTH = 36 + 72 + 80 + 80 + 100 + 110;
const PHONE_SELECT_COL_WIDTH = 44;
const PHONE_NAME_COL_MIN_WIDTH = 220;

const OUTPUT_TYPE_LABELS = {
  pass_fail: "Pass/fail",
  percentage: "Percentage",
  deterministic: "Choices",
};

// ── Inline Detail Panel ──
//
// Panel content is type-aware. Three distinct shapes:
//   - LLM / Agent  → Output, Model, Variables, (Choices if deterministic), Instructions
//   - Code         → Output, Pass Threshold, Variables, Code snippet
//   - Composite    → Output, Aggregation, Children list with weights
// Previously every eval showed the same fields which produced meaningless
// "Model: —" rows for code evals and hid the actual child eval info on
// composite templates.

const LabeledValue = ({ label, value }) => (
  <Box>
    <Typography
      variant="caption"
      color="text.disabled"
      sx={{ fontSize: "11px" }}
    >
      {label}
    </Typography>
    <Typography variant="body2" sx={{ fontSize: "11px" }}>
      {value || "—"}
    </Typography>
  </Box>
);
LabeledValue.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.node,
};

const SectionLabel = ({ children }) => (
  <Typography
    variant="caption"
    color="text.disabled"
    sx={{ fontSize: "11px", mb: 0.5, display: "block" }}
  >
    {children}
  </Typography>
);
SectionLabel.propTypes = { children: PropTypes.node };

const CodeBlock = ({ content }) => (
  <Box
    sx={{
      p: 1,
      borderRadius: "4px",
      maxHeight: 160,
      overflow: "auto",
      bgcolor: "background.neutral",
      border: "1px solid",
      borderColor: "divider",
    }}
  >
    <Typography
      variant="body2"
      sx={{
        fontSize: "11px",
        fontFamily: "monospace",
        whiteSpace: "pre-wrap",
        wordBreak: "break-word",
      }}
    >
      {content}
    </Typography>
  </Box>
);
CodeBlock.propTypes = {
  content: PropTypes.string.isRequired,
  theme: PropTypes.object.isRequired,
};

const VariablesList = ({ variables }) => {
  if (!variables?.length) return null;
  return (
    <Box>
      <SectionLabel>Variables</SectionLabel>
      <Box sx={{ display: "flex", gap: 0.5, flexWrap: "wrap" }}>
        {variables.map((v) => (
          <Chip
            key={v}
            label={`{{${v}}}`}
            size="small"
            sx={{
              fontFamily: "monospace",
              bgcolor: "action.hover",
              color: "primary.main",
              "& .MuiChip-label": { px: 0.5 },
            }}
          />
        ))}
      </Box>
    </Box>
  );
};
VariablesList.propTypes = { variables: PropTypes.array };

const EvalDetailPanel = ({ evalData }) => {
  const theme = useTheme();
  const templateId =
    evalData?.templateId || evalData?.template_id || evalData?.id;

  const { data: configData, isLoading } = useQuery({
    ...evalDetailQuery(templateId),
    enabled: !!templateId,
    staleTime: 30000,
  });

  // `template_type` tells us single vs composite; `eval_type` splits single
  // into llm / agent / code. Fall back to the row data (evalData) when the
  // detail fetch hasn't resolved yet so the panel still renders something.
  const templateType =
    configData?.template_type ||
    configData?.templateType ||
    evalData?.template_type ||
    "single";
  const isComposite = templateType === "composite";

  const { data: compositeDetail, isLoading: isLoadingComposite } =
    useCompositeDetail(isComposite ? templateId : null, isComposite);

  const normalizedConfigData = normalizeEvalPickerEval(configData);
  const normalizedEvalData = normalizeEvalPickerEval(evalData);

  const evalType =
    normalizedConfigData?.evalType || normalizedEvalData?.evalType || "llm";
  const outputType =
    normalizedConfigData?.outputType || normalizedEvalData?.outputType || "";
  const description = configData?.description || evalData?.description || "";
  const model = configData?.model || evalData?.model || "";
  const passThreshold =
    configData?.pass_threshold ??
    configData?.passThreshold ??
    evalData?.passThreshold;
  const config = configData?.config || {};
  const requiredKeys =
    normalizedConfigData?.requiredKeys ||
    normalizedEvalData?.requiredKeys ||
    [];
  const choicesMap =
    config.choicesMap ||
    config.choices_map ||
    configData?.choice_scores ||
    configData?.choicesMap ||
    {};
  const instructions = configData?.instructions || evalData?.instructions || "";
  const code =
    getEvalCode(normalizedConfigData) || getEvalCode(normalizedEvalData);
  const codeLanguage =
    getEvalCodeLanguage(normalizedConfigData) ||
    getEvalCodeLanguage(normalizedEvalData);

  // For composite evals, variables are the union of child required_keys —
  // the same derivation used by EvalPickerConfigFull so the panel matches
  // what the mapping UI will later show.
  const compositeVariables = useMemo(() => {
    if (!isComposite || !compositeDetail?.children) return [];
    const union = new Set();
    compositeDetail.children.forEach((c) => {
      (c?.required_keys || []).forEach((k) => union.add(k));
    });
    return [...union];
  }, [isComposite, compositeDetail]);

  if (isLoading || (isComposite && isLoadingComposite)) {
    return (
      <Box sx={{ p: 2, display: "flex", flexDirection: "column", gap: 1 }}>
        <Skeleton width="60%" height={20} />
        <Skeleton width="40%" height={16} />
        <Skeleton width="100%" height={60} />
      </Box>
    );
  }

  const panelSx = {
    p: 2,
    bgcolor: "background.neutral",
    display: "flex",
    flexDirection: "column",
    gap: 1.5,
  };

  // ── Composite ──
  if (isComposite) {
    const children = compositeDetail?.children || [];
    const aggregation =
      compositeDetail?.aggregation_function ||
      compositeDetail?.aggregationFunction ||
      "weighted_avg";
    const showChildWeights =
      compositeDetail?.aggregation_enabled !== false &&
      (aggregation === "weighted_average" || usesWeights(aggregation));
    return (
      <Box sx={panelSx}>
        <Box sx={{ display: "flex", gap: 3, flexWrap: "wrap" }}>
          <LabeledValue
            label="Output Type"
            value={OUTPUT_TYPE_LABELS[outputType] || outputType}
          />
          <LabeledValue label="Aggregation" value={aggregation} />
          <LabeledValue label="Children" value={children.length} />
        </Box>

        {description && (
          <Typography
            variant="body2"
            color="text.secondary"
            sx={{ fontSize: "11px" }}
          >
            {description}
          </Typography>
        )}

        <Box>
          <SectionLabel>Child evaluations</SectionLabel>
          <Box
            sx={{
              display: "flex",
              flexDirection: "column",
              gap: 0.5,
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "4px",
              p: 1,
              maxHeight: 200,
              overflow: "auto",
            }}
          >
            {children.length === 0 ? (
              <Typography variant="caption" color="text.disabled">
                No child evals configured
              </Typography>
            ) : (
              children.map((c) => (
                <Box
                  key={c.child_id || c.id || c.name}
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 1,
                  }}
                >
                  <Typography
                    variant="body2"
                    sx={{ fontSize: "11px", fontWeight: 500 }}
                    noWrap
                  >
                    {c.name || c.child_name || c.child_id}
                  </Typography>
                  {showChildWeights && (
                    <Typography
                      variant="caption"
                      sx={{
                        fontSize: "11px",
                        color: "text.tertiary",
                        fontVariantNumeric: "tabular-nums",
                      }}
                    >
                      {`weight ${c.weight ?? 1}`}
                    </Typography>
                  )}
                </Box>
              ))
            )}
          </Box>
        </Box>

        <VariablesList variables={compositeVariables} />
      </Box>
    );
  }

  // ── Code ──
  if (evalType === "code") {
    return (
      <Box sx={panelSx}>
        <Box sx={{ display: "flex", gap: 3, flexWrap: "wrap" }}>
          <LabeledValue
            label="Output Type"
            value={OUTPUT_TYPE_LABELS[outputType] || outputType}
          />
          {passThreshold != null && (
            <LabeledValue
              label="Pass Threshold"
              value={`${Math.round(passThreshold * 100)}%`}
            />
          )}
          <LabeledValue label="Language" value={codeLanguage} />
        </Box>

        {description && (
          <Typography
            variant="body2"
            color="text.secondary"
            sx={{ fontSize: "11px" }}
          >
            {description}
          </Typography>
        )}

        <VariablesList variables={requiredKeys} />

        {code && (
          <Box>
            <SectionLabel>Code</SectionLabel>
            <CodeBlock content={code} theme={theme} />
          </Box>
        )}
      </Box>
    );
  }

  // ── LLM / Agent (single) ──
  return (
    <Box sx={panelSx}>
      <Box sx={{ display: "flex", gap: 3, flexWrap: "wrap" }}>
        <LabeledValue
          label="Output Type"
          value={OUTPUT_TYPE_LABELS[outputType] || outputType}
        />
        {model && <LabeledValue label="Model" value={model} />}
        <LabeledValue
          label="Kind"
          value={
            typedEvalLabel(evalType) ??
            (evalType === "agent" ? "Agent" : "LLM-as-a-judge")
          }
        />
      </Box>
      {/* integration S9: a typed eval's definition, read-only. It gets the
          description shown below, so a tree described by its own summary
          line says it once (M10, W7 review SF6). */}
      <TypedEvalPickerSummary
        evalType={evalType}
        evalData={configData && { ...configData, description }}
      />

      {description && (
        <Typography
          variant="body2"
          color="text.secondary"
          sx={{ fontSize: "11px" }}
        >
          {description}
        </Typography>
      )}

      <VariablesList variables={requiredKeys} />

      {Object.keys(choicesMap).length > 0 && (
        <Box>
          <SectionLabel>Choices</SectionLabel>
          <Box sx={{ display: "flex", gap: 0.5, flexWrap: "wrap" }}>
            {Object.entries(choicesMap).map(([label, score]) => (
              <Chip
                key={label}
                label={`${label} = ${score}`}
                size="small"
                variant="outlined"
                sx={{
                  "& .MuiChip-label": { px: 0.5 },
                }}
              />
            ))}
          </Box>
        </Box>
      )}

      {instructions && (
        <Box>
          <SectionLabel>Instructions</SectionLabel>
          <CodeBlock content={instructions} theme={theme} />
        </Box>
      )}
    </Box>
  );
};

EvalDetailPanel.propTypes = { evalData: PropTypes.object.isRequired };

// ── Loading skeleton rows ──

const SkeletonRows = (
  { count = 8, multiSelect = false }, // eslint-disable-line react/prop-types
) => (
  <>
    {Array.from({ length: count }).map((_, i) => (
      <TableRow key={i}>
        {multiSelect && (
          <TableCell sx={{ width: 36, p: 0.5 }}>
            <Skeleton variant="rectangular" width={18} height={18} />
          </TableCell>
        )}
        <TableCell sx={{ width: 40, p: 0.5 }}>
          <Skeleton variant="circular" width={24} height={24} />
        </TableCell>
        <TableCell sx={{ p: 0.5 }}>
          <Skeleton width={60} height={26} sx={{ borderRadius: 1 }} />
        </TableCell>
        <TableCell>
          <Skeleton width="70%" />
        </TableCell>
        <TableCell>
          <Skeleton width={50} />
        </TableCell>
        <TableCell>
          <Skeleton width={40} />
        </TableCell>
        <TableCell>
          <Skeleton width={70} />
        </TableCell>
        <TableCell>
          <Skeleton width={80} />
        </TableCell>
      </TableRow>
    ))}
  </>
);

// ── Added evals ──

/*
  The evals already on the caller, in their own box under the category chips.
  Collapsed by default with a count, so the list below is only what can still
  be added. A search that matches an added eval opens the box and narrows it
  too — looking for an eval you already have should say so, not come back empty.
*/
const AddedEvalsSection = ({ addedEvals, searchQuery, action }) => {
  // `open` is a tri-state override: null lets the search decide (expanded
  // whenever it matches something); true/false is the user's last click on
  // the header. A plain boolean toggle would do nothing while a search match
  // forces the box open, and would leave it stuck open after the search that
  // opened it was cleared.
  const [open, setOpen] = useState(null);
  const q = (searchQuery || "").trim().toLowerCase();
  const shown = q
    ? addedEvals.filter((e) =>
        `${e.name} ${e.meta || ""}`.toLowerCase().includes(q),
      )
    : addedEvals;
  const expanded = open ?? Boolean(q && shown.length > 0);

  // A new search re-arms auto-expand only when the user had closed the box;
  // a box they opened stays open and says when nothing matches.
  useEffect(() => {
    setOpen((v) => (v === false ? null : v));
  }, [q]);

  if (!addedEvals.length) return null;
  return (
    <Box
      sx={{
        flexShrink: 0,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        overflow: "hidden",
        mb: 1.5,
      }}
    >
      <ButtonBase
        onClick={() => setOpen(!expanded)}
        aria-expanded={expanded}
        sx={{
          width: "100%",
          display: "flex",
          alignItems: "center",
          gap: 1,
          px: 1.5,
          py: 1,
          justifyContent: "flex-start",
          textAlign: "left",
          "&:hover": { bgcolor: "action.hover" },
        }}
      >
        <Iconify
          icon="solar:alt-arrow-right-linear"
          width={13}
          sx={{
            color: "text.secondary",
            transition: "transform 150ms",
            transform: expanded ? "rotate(90deg)" : "none",
          }}
        />
        <Iconify
          icon="solar:check-circle-linear"
          width={14}
          sx={{ color: "text.secondary" }}
        />
        <Typography sx={{ fontSize: "11px", fontWeight: 600 }}>
          Added evaluations
        </Typography>
        <Typography
          sx={{
            fontSize: "11px",
            fontWeight: 400,
            color: "text.tertiary",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {q ? `${shown.length}/${addedEvals.length}` : addedEvals.length}
        </Typography>
      </ButtonBase>
      <Collapse in={expanded} timeout={150} unmountOnExit>
        <Box
          sx={{
            borderTop: "1px solid",
            borderColor: "divider",
            maxHeight: 188,
            overflowY: "auto",
          }}
        >
          {shown.length === 0 ? (
            <Typography
              sx={{
                px: 1.5,
                py: 1.25,
                fontSize: "11px",
                color: "text.secondary",
              }}
            >
              None of the added evaluations match your search.
            </Typography>
          ) : (
            shown.map((e, i) => (
              <Box
                key={`${e.id ?? ""}::${e.name ?? ""}`}
                sx={{
                  display: "flex",
                  alignItems: "center",
                  gap: 1,
                  px: 1.5,
                  py: 0.75,
                  borderTop: i ? "1px solid" : "none",
                  borderColor: "border.subtle",
                }}
              >
                <Iconify
                  icon="solar:check-read-linear"
                  width={13}
                  sx={{ color: "success.main", flexShrink: 0 }}
                />
                <Typography
                  noWrap
                  sx={{ fontSize: "11px", fontWeight: 500, minWidth: 0 }}
                >
                  {e.name}
                </Typography>
                <Box sx={{ flex: 1 }} />
                {e.meta && (
                  <Typography
                    noWrap
                    sx={{
                      fontSize: "11px",
                      color: "text.tertiary",
                      flexShrink: 0,
                    }}
                  >
                    {e.meta}
                  </Typography>
                )}
                {action && (!action.show || action.show(e)) && (
                  <Button
                    size="small"
                    variant="outlined"
                    disabled={action.disabled}
                    onClick={() => action.onClick(e)}
                    sx={{ position: "relative", flexShrink: 0 }}
                  >
                    <Box
                      component="span"
                      sx={{ opacity: action.busyName === e.name ? 0 : 1 }}
                    >
                      {action.label}
                    </Box>
                    {action.busyName === e.name && (
                      <CircularProgress
                        size={12}
                        color="inherit"
                        sx={{
                          position: "absolute",
                          top: "50%",
                          left: "50%",
                          mt: "-6px",
                          ml: "-6px",
                        }}
                      />
                    )}
                  </Button>
                )}
              </Box>
            ))
          )}
        </Box>
      </Collapse>
    </Box>
  );
};

AddedEvalsSection.propTypes = {
  addedEvals: PropTypes.array.isRequired,
  searchQuery: PropTypes.string,
  action: PropTypes.shape({
    label: PropTypes.string.isRequired,
    onClick: PropTypes.func.isRequired,
    // Name of the added eval whose action is in flight; its row shows a spinner.
    // Matched by name because one template can back several added evals.
    busyName: PropTypes.string,
    disabled: PropTypes.bool,
    show: PropTypes.func,
  }),
};

// ── Main Component ──

const EvalPickerList = ({ onSelectEval }) => {
  const {
    existingEvals,
    source,
    sourceId,
    lockedFilters,
    multiSelect,
    selectedIds,
    onToggleSelect,
    addedEvals,
    addedEvalAction,
    formatEvalName,
  } = useEvalPickerContext();
  const useScopedEvals = source === "dataset" || source === "experiment";
  // No host of this picker can run a decision tree or a remote scorer: the runs
  // of datasets, experiments, tasks and simulations have no evaluator for it,
  // so an added one would fail on every row. It runs from its own page.
  const listFilters = useMemo(
    () => ({
      ...lockedFilters,
      eval_type_not: [
        ...new Set([
          ...(lockedFilters?.eval_type_not ?? []),
          ...OWN_PAGE_EVAL_TYPES,
        ]),
      ],
    }),
    [lockedFilters],
  );
  const {
    items,
    total,
    isLoading,
    isSearching,
    searchQuery,
    setSearchQuery,
    page,
    setPage,
    pageSize,
    setPageSize,
    sorting,
    setSorting,
    filters,
    setFilters,
    filterCombinator,
    setFilterCombinator,
    supportsOrCombinator,
    orDisabledReason,
  } = useEvalPickerData({
    sourceId: useScopedEvals ? sourceId : null,
    enabled: true,
    lockedFilters: listFilters,
  });

  const [filterAnchorEl, setFilterAnchorEl] = useState(null);
  const [expandedEvalId, setExpandedEvalId] = useState(null);

  const isAlreadyAdded = useCallback(
    (evalId) =>
      existingEvals?.some(
        (e) =>
          e.id === evalId ||
          e.eval_template_id === evalId ||
          e.template_id === evalId ||
          e["templateId"] === evalId,
      ),
    [existingEvals],
  );

  // With the box on, added evals live there and are left out of the list —
  // matched by template id, or by name for rows the caller knows only by name.
  const listItems = useMemo(() => {
    if (!Array.isArray(addedEvals)) return items;
    const addedIds = new Set(addedEvals.map((e) => e.id));
    const addedNames = new Set(
      addedEvals.map((e) =>
        String(e.name || "")
          .trim()
          .toLowerCase(),
      ),
    );
    return items.filter(
      (e) =>
        !isAlreadyAdded(e.id) &&
        !addedIds.has(e.id) &&
        !addedNames.has(
          String(e.name || "")
            .trim()
            .toLowerCase(),
        ),
    );
  }, [items, addedEvals, isAlreadyAdded]);

  const activeFilterCount = useMemo(() => {
    if (!filters) return 0;
    let count = 0;
    if (filters.eval_type?.length) count += filters.eval_type.length;
    if (filters.output_type?.length) count += filters.output_type.length;
    if (filters.owner) count += 1;
    if (filters.template_type) count += 1;
    if (filters.search) count += 1;
    if (filters.tags?.length) count += filters.tags.length;
    return count;
  }, [filters]);

  const toggleExpand = useCallback((evalId) => {
    setExpandedEvalId((prev) => (prev === evalId ? null : evalId));
  }, []);

  const sortField = sorting[0]?.id || "last_updated";
  const sortDesc = sorting[0]?.desc ?? true;
  const handleSort = useCallback(
    (field) => {
      setSorting([{ id: field, desc: sortField === field ? !sortDesc : true }]);
    },
    [setSorting, sortField, sortDesc],
  );

  const headerCellSx = {
    fontSize: "11px",
    fontWeight: 600,
    color: "text.secondary",
    py: 1,
    px: 1,
    whiteSpace: "nowrap",
    borderBottom: "1px solid",
    borderColor: "divider",
  };
  const bodyCellSx = {
    fontSize: "11px",
    py: 0.75,
    px: 1,
    borderBottom: "1px solid",
    borderColor: "divider",
  };

  return (
    <Box
      sx={{
        height: "100%",
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
        minHeight: 0,
        overflow: "hidden",
      }}
    >
      {/* Top Controls */}
      <Box
        sx={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          gap: 1,
        }}
      >
        <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
          <FormSearchField
            size="small"
            placeholder="Search evaluations..."
            sx={{
              minWidth: "250px",
              "& .MuiOutlinedInput-root": { height: "32px" },
            }}
            searchQuery={searchQuery}
            onChange={(e) => {
              setSearchQuery(e.target.value);
              setPage(0);
              setExpandedEvalId(null);
            }}
            InputProps={
              isSearching && searchQuery.trim()
                ? {
                    endAdornment: (
                      <InputAdornment position="end">
                        <CircularProgress
                          size={14}
                          thickness={5}
                          aria-label="Searching evaluations"
                        />
                      </InputAdornment>
                    ),
                  }
                : undefined
            }
          />

          <Button
            size="small"
            variant="outlined"
            startIcon={<Iconify icon="solar:filter-linear" width={13} />}
            onClick={(e) => setFilterAnchorEl(e.currentTarget)}
            sx={{
              borderColor: activeFilterCount > 0 ? "primary.main" : "divider",
              color: activeFilterCount > 0 ? "primary.main" : "text.secondary",
            }}
          >
            Filter{activeFilterCount > 0 ? ` (${activeFilterCount})` : ""}
          </Button>
        </Box>
      </Box>

      {/* Quick tag filters */}

      <Box
        sx={{
          display: "flex",
          gap: 0.5,
          flexWrap: "wrap",
          alignItems: "center",
        }}
      >
        {EVAL_TAGS.map((tag) => {
          const activeTagValues = filters?.tags || [];
          const tagValues = tag.match || [tag.value];
          const isActive = tagValues.some((v) => activeTagValues.includes(v));
          return (
            <Chip
              key={tag.value}
              icon={<Iconify icon={tag.icon} width={13} />}
              label={tag.label}
              size="small"
              variant={isActive ? "filled" : "outlined"}
              color={isActive ? "primary" : "default"}
              onClick={() => {
                if (isActive) {
                  const toRemove = new Set(tagValues);
                  setFilters((prev) => {
                    const safe = prev || {};
                    const remaining = (safe.tags || []).filter(
                      (v) => !toRemove.has(v),
                    );
                    if (!remaining.length) {
                      const next = { ...safe };
                      delete next.tags;
                      return Object.keys(next).length ? next : null;
                    }
                    return { ...safe, tags: remaining };
                  });
                } else {
                  setFilters((prev) => {
                    const safe = prev || {};
                    return {
                      ...safe,
                      tags: [...(safe.tags || []), ...tagValues],
                    };
                  });
                }
                setPage(0);
                setExpandedEvalId(null);
              }}
              sx={{ cursor: "pointer" }}
            />
          );
        })}
        {filters?.tags?.length ? (
          <Chip
            label="Clear"
            size="small"
            variant="outlined"
            onDelete={() => {
              setFilters((prev) => {
                const safe = prev || {};
                const next = { ...safe };
                delete next.tags;
                return Object.keys(next).length ? next : null;
              });
              setPage(0);
              setExpandedEvalId(null);
            }}
          />
        ) : null}
      </Box>

      {Array.isArray(addedEvals) && (
        <AddedEvalsSection
          addedEvals={addedEvals}
          searchQuery={searchQuery}
          action={addedEvalAction}
        />
      )}

      {/* Scrollable Table */}
      <TableContainer sx={{ flex: 1, overflow: "auto", minHeight: 0 }}>
        <Table
          size="small"
          stickyHeader
          sx={(theme) => ({
            tableLayout: "fixed",
            // On a phone the fixed columns alone are wider than the drawer,
            // which squeezed the name column to nothing. The table keeps room
            // for the name and scrolls sideways instead.
            [theme.breakpoints.down("sm")]: {
              minWidth:
                (multiSelect ? PHONE_SELECT_COL_WIDTH : 0) +
                PHONE_FIXED_COLS_WIDTH +
                PHONE_NAME_COL_MIN_WIDTH,
            },
          })}
        >
          <TableHead>
            <TableRow>
              {multiSelect && <TableCell sx={{ ...headerCellSx, width: 44 }} />}
              <TableCell sx={{ ...headerCellSx, width: 36 }} />
              <TableCell sx={{ ...headerCellSx, width: 72 }} />
              <TableCell sx={{ ...headerCellSx }}>
                <TableSortLabel
                  active={sortField === "name"}
                  direction={sortField === "name" && !sortDesc ? "asc" : "desc"}
                  onClick={() => handleSort("name")}
                >
                  Evaluation Name
                </TableSortLabel>
              </TableCell>
              <TableCell sx={{ ...headerCellSx, width: 80 }}>Type</TableCell>
              <TableCell sx={{ ...headerCellSx, width: 80 }}>
                Eval Type
              </TableCell>
              <TableCell sx={{ ...headerCellSx, width: 100 }}>Output</TableCell>
              <TableCell sx={{ ...headerCellSx, width: 110 }}>
                <TableSortLabel
                  active={sortField === "created_by_name"}
                  direction={
                    sortField === "created_by_name" && !sortDesc
                      ? "asc"
                      : "desc"
                  }
                  onClick={() => handleSort("created_by_name")}
                >
                  Created By
                </TableSortLabel>
              </TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {isLoading ? (
              <SkeletonRows multiSelect={multiSelect} />
            ) : listItems.length === 0 ? (
              <TableRow>
                <TableCell
                  colSpan={multiSelect ? 8 : 7}
                  align="center"
                  sx={{ py: 6, color: "text.disabled" }}
                >
                  {items.length > 0
                    ? "Every matching evaluation on this page is already added."
                    : "No evaluations found"}
                  {/* Someone who looks for their own tree learns why. */}
                  {items.length === 0 &&
                  searchQuery.trim() &&
                  isSurfaceShown("evals.dag") ? (
                    <Typography
                      variant="caption"
                      color="text.secondary"
                      sx={{ display: "block", mt: 0.5 }}
                    >
                      Decision trees can&apos;t be added here. Open the tree in
                      Evals to run it on a dataset.
                    </Typography>
                  ) : null}
                </TableCell>
              </TableRow>
            ) : (
              listItems.map((evalItem) => {
                const isExpanded = expandedEvalId === evalItem.id;
                const added = isAlreadyAdded(evalItem.id);
                const createdBy = evalItem.created_by_name || "Unknown";
                const isSystem = createdBy === "System";
                const shownName = formatEvalName
                  ? formatEvalName(evalItem.name)
                  : evalItem.name;

                return [
                  /* Main row */
                  <TableRow
                    key={evalItem.id}
                    hover
                    onClick={() => toggleExpand(evalItem.id)}
                    sx={{
                      cursor: "pointer",
                      bgcolor: isExpanded ? "action.selected" : "inherit",
                      "&:hover": { bgcolor: "action.hover" },
                    }}
                  >
                    {/* Multi-select checkbox */}
                    {multiSelect && (
                      <TableCell sx={{ ...bodyCellSx, width: 36, px: 0.5 }}>
                        <Checkbox
                          size="small"
                          disabled={added}
                          checked={added || !!selectedIds?.has(evalItem.id)}
                          onClick={(e) => e.stopPropagation()}
                          onChange={() => onToggleSelect?.(evalItem)}
                          inputProps={{
                            "aria-label": `Select ${evalItem.name}`,
                          }}
                          sx={{ p: 0.25 }}
                        />
                      </TableCell>
                    )}

                    {/* Expand chevron */}
                    <TableCell sx={{ ...bodyCellSx, width: 36, px: 0.5 }}>
                      <IconButton size="small" sx={{ p: 0.25 }}>
                        <Iconify
                          icon={
                            isExpanded
                              ? "solar:alt-arrow-down-bold"
                              : "solar:alt-arrow-right-bold"
                          }
                          width={13}
                          sx={{
                            color: isExpanded
                              ? "primary.main"
                              : "text.disabled",
                          }}
                        />
                      </IconButton>
                    </TableCell>

                    {/* Add button */}
                    <TableCell sx={{ ...bodyCellSx, width: 72, px: 0.5 }}>
                      <Button
                        size="small"
                        variant={added ? "outlined" : "contained"}
                        disabled={added}
                        onClick={(e) => {
                          e.stopPropagation();
                          onSelectEval(evalItem);
                        }}
                        sx={{
                          minWidth: 50,
                        }}
                      >
                        {added ? "Added" : "Add"}
                      </Button>
                    </TableCell>

                    {/* Name */}
                    <TableCell sx={bodyCellSx}>
                      {/* A long name ends in an ellipsis on a phone instead of
                          running under the Type column; the full name is in
                          the title. */}
                      <Box
                        sx={(theme) => ({
                          display: "flex",
                          alignItems: "center",
                          gap: 0.75,
                          [theme.breakpoints.down("sm")]: { minWidth: 0 },
                        })}
                      >
                        <Typography
                          variant="body2"
                          noWrap
                          title={shownName}
                          sx={(theme) => ({
                            fontWeight: 500,
                            fontSize: "11px",
                            [theme.breakpoints.down("sm")]: { minWidth: 0 },
                          })}
                        >
                          {shownName}
                        </Typography>
                        {evalItem.current_version &&
                          !evalItem.is_draft &&
                          evalItem.current_version !== "draft" && (
                            <VersionBadge version={evalItem.current_version} />
                          )}
                      </Box>
                    </TableCell>

                    {/* Type */}
                    <TableCell sx={{ ...bodyCellSx, width: 80 }}>
                      <TypeBadge type={evalItem.template_type} />
                    </TableCell>

                    {/* Eval Type */}
                    <TableCell sx={{ ...bodyCellSx, width: 80 }}>
                      <EvalTypeBadge type={evalItem.eval_type} />
                    </TableCell>

                    {/* Output */}
                    <TableCell sx={{ ...bodyCellSx, width: 100 }}>
                      <Typography
                        variant="body2"
                        noWrap
                        sx={{ fontSize: "11px" }}
                      >
                        {OUTPUT_TYPE_LABELS[evalItem.output_type] ||
                          evalItem.output_type}
                      </Typography>
                    </TableCell>

                    {/* Created By */}
                    <TableCell sx={{ ...bodyCellSx, width: 110 }}>
                      <Tooltip title={createdBy} placement="top" arrow>
                        <Box
                          sx={{
                            display: "flex",
                            alignItems: "center",
                            gap: 0.5,
                          }}
                        >
                          <Avatar
                            sx={{
                              width: 20,
                              height: 20,
                              fontSize: "11px",
                              fontWeight: 600,
                            }}
                          >
                            {isSystem ? (
                              <Iconify
                                icon="solar:shield-check-bold"
                                width={11}
                              />
                            ) : (
                              getInitials(createdBy)
                            )}
                          </Avatar>
                          <Typography
                            variant="body2"
                            noWrap
                            sx={{ fontSize: "11px" }}
                          >
                            {createdBy}
                          </Typography>
                        </Box>
                      </Tooltip>
                    </TableCell>
                  </TableRow>,

                  /* Expanded detail row */
                  isExpanded && (
                    <TableRow key={`${evalItem.id}-detail`}>
                      <TableCell
                        colSpan={multiSelect ? 8 : 7}
                        sx={{
                          p: 0,
                          borderBottom: "1px solid",
                          borderColor: "divider",
                        }}
                      >
                        <EvalDetailPanel evalData={evalItem} />
                      </TableCell>
                    </TableRow>
                  ),
                ];
              })
            )}
          </TableBody>
        </Table>
      </TableContainer>

      {/* Pagination */}
      <DataTablePagination
        page={page}
        pageSize={pageSize}
        total={total}
        onPageChange={(p) => {
          setPage(p);
          setExpandedEvalId(null);
        }}
        onPageSizeChange={(size) => {
          setPageSize(size);
          setPage(0);
          setExpandedEvalId(null);
        }}
      />

      {/* Filter panel */}
      <EvalFilterPanel
        anchorEl={filterAnchorEl}
        open={Boolean(filterAnchorEl)}
        onClose={() => setFilterAnchorEl(null)}
        currentFilters={filters}
        lockedFilters={listFilters}
        supportsOrCombinator={supportsOrCombinator}
        orDisabledReason={orDisabledReason}
        filterCombinator={filterCombinator}
        onFilterCombinatorChange={(next) => {
          setFilterCombinator(next);
          setPage(0);
          setExpandedEvalId(null);
        }}
        onApply={(newFilters) => {
          setFilters(newFilters);
          if (!newFilters) setFilterCombinator("and");
          setPage(0);
          setExpandedEvalId(null);
        }}
      />
    </Box>
  );
};

EvalPickerList.propTypes = { onSelectEval: PropTypes.func.isRequired };

export default EvalPickerList;

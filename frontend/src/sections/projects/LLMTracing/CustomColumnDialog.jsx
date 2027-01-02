import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  TextField,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import AttributeInventoryControls from "./AttributeInventoryControls";
import { getRequestedTraceAttributeKeys } from "./traceAttributeRequest";

const UTF8_ENCODER = new TextEncoder();

const evaluateAttributeKeyBudget = (keys, budget) => {
  if (!budget) {
    return { overBudget: false, count: keys.length, totalBytes: 0, reason: null };
  }
  const count = keys.length;
  const overChars = keys.some((key) => [...key].length > budget.maxKeyChars);
  const totalBytes = keys.reduce(
    (sum, key) => sum + UTF8_ENCODER.encode(key).length,
    0,
  );
  const overKeys = count > budget.maxKeys;
  const overBytes = totalBytes > budget.totalMaxUtf8Bytes;
  let reason = null;
  if (overChars) {
    reason = `Each custom column key must be at most ${budget.maxKeyChars} characters.`;
  } else if (overKeys) {
    reason = `Select at most ${budget.maxKeys} custom attribute columns (${count}/${budget.maxKeys}).`;
  } else if (overBytes) {
    reason = `Combined custom attribute keys must be at most ${budget.totalMaxUtf8Bytes} bytes (${totalBytes}/${budget.totalMaxUtf8Bytes} bytes).`;
  }
  return {
    overBudget: overChars || overKeys || overBytes,
    count,
    totalBytes,
    reason,
  };
};

// Normalize an attribute entry to a string key.
// The API may return plain strings OR objects like {key, type}.
const attrKey = (attr) =>
  typeof attr === "string" ? attr : attr?.key ?? String(attr);

const CustomColumnDialog = ({
  open,
  onClose,
  attributes,
  existingColumns,
  onAddColumns,
  onRemoveColumns,
  onAttributeSearchChange,
  hasNextAttributePage,
  fetchNextAttributePage,
  isFetchingNextAttributePage,
  inventoryControlProps,
  // Skill-trace columns offered under "Skills" (SKILL-TRACES §7.1, UX-12):
  // [{ id, name }]. Never added by default; only shown when the caller
  // passes them (the skillTraces flag is on and the tab is traces).
  skillColumns,
  skillColumnsTitle = "Skills",
  attributeKeyBudget = null,
}) => {
  const [search, setSearch] = useState("");
  const attributeListRef = useRef(null);

  // IDs of custom columns already added to the grid
  const existingCustomIds = useMemo(
    () =>
      new Set(
        (existingColumns || [])
          .filter((c) => c.groupBy === "Custom Columns")
          .map((c) => c.id),
      ),
    [existingColumns],
  );

  // Track checked state — starts from existing custom columns
  const [checked, setChecked] = useState(new Set());
  const [budgetNotice, setBudgetNotice] = useState(null);

  // Sync checked state when dialog opens
  useEffect(() => {
    if (open) {
      setChecked(new Set(existingCustomIds));
      setBudgetNotice(null);
      setSearch("");
      onAttributeSearchChange?.("");
    }
  }, [open, existingCustomIds, onAttributeSearchChange]);

  const filteredAttributes = useMemo(() => {
    const allAttrs = attributes || [];
    // Visible first-class columns are already shown. Keep hidden first-class
    // attributes selectable: choosing one promotes it to a persisted custom
    // visibility override without creating a duplicate grid column.
    const visibleStandardIds = new Set(
      (existingColumns || [])
        .filter((c) => c.groupBy !== "Custom Columns" && c.isVisible !== false)
        .map((c) => c.id),
    );
    // Build the union of API-surfaced attributes and currently-added
    // custom column ids. A custom column whose source attribute is no
    // longer returned by the API (restored from a saved view, or the
    // span attribute roll-up has rotated out the key) must still appear
    // here — otherwise it stays in state, invisibly checked, and the
    // panel's "X added" badge drifts above the user's selection (TH-4139).
    const seen = new Set((skillColumns || []).map((column) => column.id));
    const merged = [];
    for (const attr of allAttrs) {
      const key = attrKey(attr);
      if (visibleStandardIds.has(key) || seen.has(key)) continue;
      seen.add(key);
      merged.push(attr);
    }
    for (const c of existingColumns || []) {
      if (c.groupBy !== "Custom Columns" || seen.has(c.id)) continue;
      seen.add(c.id);
      merged.push(c.id);
    }
    if (!search.trim()) return merged;
    const q = search.toLowerCase();
    return merged.filter((attr) => attrKey(attr).toLowerCase().includes(q));
  }, [attributes, existingColumns, search, skillColumns]);
  const skillColumnNames = useMemo(
    () =>
      new Map((skillColumns || []).map((column) => [column.id, column.name])),
    [skillColumns],
  );
  const filteredSkillColumns = useMemo(() => {
    const list = skillColumns || [];
    if (!search.trim()) return list;
    const q = search.toLowerCase();
    return list.filter(
      (column) =>
        column.name.toLowerCase().includes(q) ||
        column.id.toLowerCase().includes(q),
    );
  }, [search, skillColumns]);

  const buildProjectedColumns = (checkedSet) => {
    const base = (existingColumns || []).filter(
      (column) => column.groupBy !== "Custom Columns" || checkedSet.has(column.id),
    );
    const additions = [...checkedSet]
      .filter((id) => !existingCustomIds.has(id))
      .map((key) => ({
        id: key,
        name: skillColumnNames.get(key) || key,
        isVisible: true,
        groupBy: "Custom Columns",
      }));
    return [...base, ...additions];
  };

  const budgetState = useMemo(
    () =>
      evaluateAttributeKeyBudget(
        getRequestedTraceAttributeKeys(buildProjectedColumns(checked)),
        attributeKeyBudget,
      ),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [attributeKeyBudget, checked, existingColumns, existingCustomIds, skillColumnNames],
  );

  const handleToggle = (key) => {
    if (checked.has(key)) {
      setBudgetNotice(null);
      setChecked((prev) => {
        const next = new Set(prev);
        next.delete(key);
        return next;
      });
      return;
    }
    const next = new Set(checked);
    next.add(key);
    if (attributeKeyBudget) {
      const nextBudget = evaluateAttributeKeyBudget(
        getRequestedTraceAttributeKeys(buildProjectedColumns(next)),
        attributeKeyBudget,
      );
      if (nextBudget.overBudget) {
        setBudgetNotice(nextBudget.reason);
        return;
      }
    }
    setBudgetNotice(null);
    setChecked(next);
  };

  const handleApply = () => {
    if (budgetState.overBudget) {
      setBudgetNotice(budgetState.reason);
      return;
    }
    const toAdd = [...checked].filter((id) => !existingCustomIds.has(id));
    const toRemove = [...existingCustomIds].filter((id) => !checked.has(id));

    if (toAdd.length > 0) {
      onAddColumns?.(
        toAdd.map((key) => ({
          id: key,
          name: skillColumnNames.get(key) || key,
          isVisible: true,
          groupBy: "Custom Columns",
        })),
      );
    }
    if (toRemove.length > 0) {
      onRemoveColumns?.(toRemove);
    }

    if (toAdd.length > 0 && toRemove.length > 0) {
      enqueueSnackbar(
        `${toAdd.length} column${toAdd.length > 1 ? "s" : ""} added, ${toRemove.length} removed`,
        { variant: "success" },
      );
    } else if (toAdd.length > 0) {
      enqueueSnackbar(
        toAdd.length === 1
          ? `Column "${skillColumnNames.get(toAdd[0]) || toAdd[0]}" added`
          : `${toAdd.length} columns added`,
        { variant: "success" },
      );
    } else if (toRemove.length > 0) {
      enqueueSnackbar(
        toRemove.length === 1
          ? `Column "${skillColumnNames.get(toRemove[0]) || toRemove[0]}" removed`
          : `${toRemove.length} columns removed`,
        { variant: "success" },
      );
    }

    onClose();
  };

  const hasChanges = useMemo(() => {
    if (checked.size !== existingCustomIds.size) return true;
    for (const id of checked) {
      if (!existingCustomIds.has(id)) return true;
    }
    return false;
  }, [checked, existingCustomIds]);

  return (
    <ClosableDialog
      open={open}
      onClose={onClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 560 } }}
      fullWidth
    >
      <DialogTitle sx={{ pb: 1 }}>
        <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
          <Iconify icon="solar:columns-3-linear" width={18} />
          <Typography variant="subtitle1" fontWeight={600}>
            Custom Columns
          </Typography>
        </Box>
        <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5 }}>
          Select span attributes to show as columns
        </Typography>
      </DialogTitle>
      <DialogContent sx={{ px: 3, pt: 1 }}>
        <TextField
          fullWidth
          size="small"
          placeholder="Search attributes..."
          value={search}
          onChange={(e) => {
            setSearch(e.target.value);
            onAttributeSearchChange?.(e.target.value);
          }}
          sx={{ mb: 1.5 }}
          InputProps={{
            startAdornment: (
              <Iconify
                icon="solar:magnifier-linear"
                width={14}
                sx={{ mr: 0.5, color: "text.disabled" }}
              />
            ),
          }}
        />
        {(budgetState.overBudget ? budgetState.reason : budgetNotice) && (
          <Alert severity="warning" sx={{ mb: 1.5 }}>
            {budgetState.overBudget ? budgetState.reason : budgetNotice}
          </Alert>
        )}
        <Box
          ref={attributeListRef}
          data-attribute-inventory-scroll-container=""
          sx={{
            maxHeight: 300,
            overflowY: "auto",
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
          }}
        >
          {filteredSkillColumns.length > 0 && (
            <Box data-custom-column-section="skills">
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ display: "block", px: 1.5, pt: 1, fontWeight: 600 }}
              >
                {skillColumnsTitle}
              </Typography>
              {filteredSkillColumns.map((column) => (
                <FormControlLabel
                  key={column.id}
                  control={
                    <Checkbox
                      size="small"
                      checked={checked.has(column.id)}
                      onChange={() => handleToggle(column.id)}
                      sx={{ p: 0.5 }}
                    />
                  }
                  label={
                    <Typography variant="body2" sx={{ fontSize: 12 }}>
                      {column.name}
                    </Typography>
                  }
                  sx={{
                    mx: 0,
                    px: 1.5,
                    py: 0.25,
                    width: "100%",
                    "&:hover": { bgcolor: "action.hover" },
                  }}
                />
              ))}
            </Box>
          )}
          {filteredAttributes.length === 0 &&
          filteredSkillColumns.length > 0 ? null : filteredAttributes.length ===
            0 ? (
            <Box sx={{ p: 2, textAlign: "center" }}>
              <Typography variant="body2" color="text.disabled">
                {attributes?.length === 0
                  ? "No attributes found for this project"
                  : "No matching attributes"}
              </Typography>
            </Box>
          ) : (
            filteredAttributes.map((attr) => {
              const key = attrKey(attr);
              return (
                <FormControlLabel
                  key={key}
                  control={
                    <Checkbox
                      size="small"
                      checked={checked.has(key)}
                      onChange={() => handleToggle(key)}
                      sx={{ p: 0.5 }}
                    />
                  }
                  label={
                    <Typography variant="body2" sx={{ fontSize: 11 }}>
                      {key}
                    </Typography>
                  }
                  sx={{
                    mx: 0,
                    px: 1.5,
                    py: 0.25,
                    width: "100%",
                    "&:hover": { bgcolor: "action.hover" },
                  }}
                />
              );
            })
          )}
        </Box>
        <AttributeInventoryControls
          hasNextPage={hasNextAttributePage}
          isFetchingNextPage={isFetchingNextAttributePage}
          onLoadMore={fetchNextAttributePage}
          {...inventoryControlProps}
          showSearch={false}
          search={search}
          scrollContainerRef={attributeListRef}
        />
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button onClick={onClose} size="small" color="inherit">
          Cancel
        </Button>
        <Button
          onClick={handleApply}
          size="small"
          variant="contained"
          disabled={!hasChanges || budgetState.overBudget}
        >
          Apply
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
};

CustomColumnDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  attributes: PropTypes.array,
  existingColumns: PropTypes.array,
  onAddColumns: PropTypes.func,
  onRemoveColumns: PropTypes.func,
  onAttributeSearchChange: PropTypes.func,
  hasNextAttributePage: PropTypes.bool,
  fetchNextAttributePage: PropTypes.func,
  isFetchingNextAttributePage: PropTypes.bool,
  inventoryControlProps: PropTypes.object,
  skillColumns: PropTypes.arrayOf(
    PropTypes.shape({ id: PropTypes.string, name: PropTypes.string }),
  ),
  skillColumnsTitle: PropTypes.string,
  attributeKeyBudget: PropTypes.shape({
    maxKeys: PropTypes.number,
    maxKeyChars: PropTypes.number,
    totalMaxUtf8Bytes: PropTypes.number,
  }),
};

export default React.memo(CustomColumnDialog);

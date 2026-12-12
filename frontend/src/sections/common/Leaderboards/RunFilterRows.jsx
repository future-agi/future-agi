// "Only include runs where": one row per condition (field / operator / value).
import React from "react";
import PropTypes from "prop-types";
import {
  Button,
  IconButton,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { FILTER_FIELDS, fieldOf, operatorsFor, newRow } from "./runFilterRows";

export default function RunFilterRows({ rows, onChange, nextId }) {
  const patch = (id, change) =>
    onChange(
      rows.map((r) => {
        if (r.id !== id) return r;
        const next = { ...r, ...change };
        if (change.field && change.field !== r.field) {
          // A new field starts with its first operator and an empty value.
          next.op = operatorsFor(change.field)[0].op;
          const f = fieldOf(change.field);
          next.value = f.type === "boolean" ? "true" : "";
        }
        return next;
      }),
    );
  return (
    <Stack gap={1} data-testid="leaderboard-filter-rows">
      {rows.length === 0 && (
        <Typography variant="body2" color="text.secondary">
          Every finished run on these datasets
        </Typography>
      )}
      {rows.map((row) => {
        const field = fieldOf(row.field);
        return (
          <Stack
            key={row.id}
            direction={{ xs: "column", sm: "row" }}
            gap={1}
            alignItems={{ sm: "center" }}
            data-testid="leaderboard-filter-row"
          >
            <TextField
              select
              size="small"
              value={row.field}
              onChange={(e) => patch(row.id, { field: e.target.value })}
              inputProps={{ "aria-label": "Field" }}
              sx={{ minWidth: 180 }}
            >
              {FILTER_FIELDS.map((f) => (
                <MenuItem key={f.name} value={f.name}>
                  {f.label}
                </MenuItem>
              ))}
            </TextField>
            <TextField
              select
              size="small"
              value={row.op}
              onChange={(e) => patch(row.id, { op: e.target.value })}
              inputProps={{ "aria-label": "Operator" }}
              sx={{ minWidth: 150 }}
            >
              {operatorsFor(row.field).map((o) => (
                <MenuItem key={o.op} value={o.op}>
                  {o.label}
                </MenuItem>
              ))}
            </TextField>
            {field?.values && field.type === "boolean" ? (
              <TextField
                select
                size="small"
                value={row.value}
                onChange={(e) => patch(row.id, { value: e.target.value })}
                inputProps={{ "aria-label": "Value" }}
                sx={{ flex: 1, minWidth: 100 }}
              >
                <MenuItem value="true">Yes</MenuItem>
                <MenuItem value="false">No</MenuItem>
              </TextField>
            ) : (
              <TextField
                size="small"
                value={row.value}
                onChange={(e) => patch(row.id, { value: e.target.value })}
                placeholder={
                  field?.values ? field.values.slice(0, 3).join(", ") : "Value"
                }
                inputProps={{
                  "aria-label": "Value",
                  inputMode: field?.type === "number" ? "decimal" : undefined,
                }}
                sx={{ flex: 1, minWidth: 100 }}
              />
            )}
            <IconButton
              size="small"
              aria-label="Remove condition"
              onClick={() => onChange(rows.filter((r) => r.id !== row.id))}
              sx={{ alignSelf: { xs: "flex-end", sm: "center" } }}
            >
              <Iconify icon="solar:trash-bin-trash-linear" width={16} />
            </IconButton>
          </Stack>
        );
      })}
      <Button
        size="small"
        sx={{ alignSelf: "flex-start" }}
        startIcon={<Iconify icon="solar:add-linear" width={16} />}
        onClick={() => onChange([...rows, newRow(nextId())])}
        data-testid="leaderboard-filter-add"
      >
        Add condition
      </Button>
    </Stack>
  );
}

RunFilterRows.propTypes = {
  rows: PropTypes.array.isRequired,
  onChange: PropTypes.func.isRequired,
  nextId: PropTypes.func.isRequired,
};

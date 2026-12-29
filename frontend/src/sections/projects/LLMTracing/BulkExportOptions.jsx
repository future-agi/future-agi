import PropTypes from "prop-types";
import {
  Checkbox,
  FormControlLabel,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";

export default function BulkExportOptions({
  columns,
  fields,
  compression,
  onFieldsChange,
  onCompressionChange,
}) {
  const all = fields === null;
  return (
    <Stack spacing={1}>
      <TextField
        select
        size="small"
        label="Compression"
        value={compression}
        onChange={(event) => onCompressionChange(event.target.value)}
      >
        <MenuItem value="none">None</MenuItem>
        <MenuItem value="gzip">Gzip</MenuItem>
      </TextField>
      <Typography variant="s3">
        Choose fields in export order. Select all includes columns discovered
        during export.
      </Typography>
      <FormControlLabel
        label="Select all fields"
        control={
          <Checkbox
            checked={all}
            indeterminate={!all && fields.length > 0}
            onChange={() => onFieldsChange(all ? [] : null)}
          />
        }
      />
      {columns.map((column) => (
        <FormControlLabel
          key={column.id}
          label={column.name}
          control={
            <Checkbox
              checked={all || fields.includes(column.id)}
              onChange={() => {
                const current = all ? columns.map((item) => item.id) : fields;
                onFieldsChange(
                  current.includes(column.id)
                    ? current.filter((id) => id !== column.id)
                    : [...current, column.id],
                );
              }}
            />
          }
        />
      ))}
      {!all && fields.length > 0 && (
        <Typography variant="s3">
          Order:{" "}
          {fields
            .map((id) => columns.find((column) => column.id === id)?.name || id)
            .join(", ")}
        </Typography>
      )}
    </Stack>
  );
}

BulkExportOptions.propTypes = {
  columns: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string.isRequired,
      name: PropTypes.string.isRequired,
    }),
  ).isRequired,
  fields: PropTypes.arrayOf(PropTypes.string),
  compression: PropTypes.oneOf(["none", "gzip"]).isRequired,
  onFieldsChange: PropTypes.func.isRequired,
  onCompressionChange: PropTypes.func.isRequired,
};

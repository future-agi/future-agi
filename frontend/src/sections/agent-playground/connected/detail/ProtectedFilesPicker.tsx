import { Box, Chip, MenuItem, Select, Typography } from "@mui/material";
import type { SelectChangeEvent } from "@mui/material";
import Iconify from "src/components/iconify";
import { MONO } from "./format";

export interface ProtectedFilesPickerProps {
  value: string[];
  files: string[];
  loading?: boolean;
  disabled?: boolean;
  onChange: (next: string[]) => void;
}

/**
 * Files no Epoch may edit, picked from the version's code tree (`versions/<v>/code/tree/`).
 * Files only: tool and prompt-section locks need engine checks not yet shipped.
 */
export default function ProtectedFilesPicker({
  value,
  files,
  loading = false,
  disabled = false,
  onChange,
}: ProtectedFilesPickerProps) {
  const taken = new Set(value);
  const available = files.filter((path) => !taken.has(path));

  const handleAdd = (event: SelectChangeEvent<string>) => {
    const picked = event.target.value;
    if (!picked || taken.has(picked)) return;
    onChange([...value, picked]);
  };

  const handleRemove = (path: string) => {
    onChange(value.filter((entry) => entry !== path));
  };

  return (
    <Box
      data-testid="protected-files-picker"
      sx={{
        display: "flex",
        flexWrap: "wrap",
        gap: 0.75,
        alignItems: "center",
      }}
    >
      {value.map((path) => (
        <Chip
          key={path}
          size="small"
          data-testid={`protected-file-chip-${path}`}
          icon={<Iconify icon="solar:document-text-linear" width={14} />}
          label={
            <Box component="span" sx={{ fontFamily: MONO }}>
              {path}
            </Box>
          }
          onDelete={disabled ? undefined : () => handleRemove(path)}
          sx={{
            color: "text.primary",
            bgcolor: "transparent",
            border: "1px solid",
            borderColor: "divider",
            "& .MuiChip-icon": { color: "text.secondary", ml: 0.75 },
          }}
        />
      ))}

      {!disabled && available.length > 0 && (
        <Select
          size="small"
          displayEmpty
          value=""
          onChange={handleAdd}
          renderValue={() => "Protect a file…"}
          inputProps={{ "aria-label": "Protect a file" }}
          MenuProps={{ PaperProps: { sx: { maxHeight: 360 } } }}
          sx={{
            height: 30,
            minWidth: 160,
            typography: "s2",
            color: "text.secondary",
            "& .MuiSelect-select": { typography: "s2", py: 0.5 },
          }}
        >
          {available.map((path) => (
            <MenuItem
              key={path}
              value={path}
              sx={{ typography: "s2", fontFamily: MONO }}
            >
              {path}
            </MenuItem>
          ))}
        </Select>
      )}

      {!disabled && available.length === 0 && value.length === 0 && (
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          {loading
            ? "Loading files…"
            : "No files in this version's archive yet."}
        </Typography>
      )}

      {disabled && value.length === 0 && (
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          None
        </Typography>
      )}
    </Box>
  );
}

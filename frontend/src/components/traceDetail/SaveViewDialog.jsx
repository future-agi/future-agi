import React, { useState, useCallback } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Divider,
  IconButton,
  Popover,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";

const SaveViewPopover = ({
  anchorEl,
  open,
  onClose,
  onSave,
  isLoading,
  description = "Save your current trace view for quick access later.",
  align = "right",
}) => {
  const [name, setName] = useState("");

  const handleSave = useCallback(() => {
    if (!name.trim()) return;
    onSave(name.trim());
    setName("");
  }, [name, onSave]);

  const handleClose = useCallback(() => {
    setName("");
    onClose();
  }, [onClose]);

  return (
    <Popover
      open={open}
      anchorEl={anchorEl}
      onClose={handleClose}
      anchorOrigin={{ vertical: "bottom", horizontal: align }}
      transformOrigin={{ vertical: "top", horizontal: align }}
      slotProps={{
        paper: {
          sx: {
            width: 320,
            borderRadius: "8px",
            border: "1px solid",
            borderColor: "divider",
            p: 1,
            mt: 0.5,
          },
        },
      }}
    >
      {/* Header */}
      <Box
        sx={{
          display: "flex",
          alignItems: "flex-start",
          gap: 0.5,
          px: 0.5,
          py: 0.25,
        }}
      >
        <Box sx={{ flex: 1 }}>
          <Typography
            sx={{
              fontSize: 13,
              fontWeight: 600,
              color: "text.primary",
              fontFamily: "'IBM Plex Sans', sans-serif",
              lineHeight: "22px",
            }}
          >
            Save view
          </Typography>
          <Typography
            sx={{
              fontSize: 12,
              color: "text.secondary",
              fontFamily: "'IBM Plex Sans', sans-serif",
              lineHeight: "18px",
            }}
          >
            {description}
          </Typography>
        </Box>
        <IconButton size="small" onClick={handleClose}>
          <Iconify icon="solar:close-linear" width={16} />
        </IconButton>
      </Box>

      <Divider sx={{ my: 1 }} />

      {/* Input */}
      <Box sx={{ px: 0.5, py: 0.25 }}>
        <TextField
          fullWidth
          size="small"
          label={
            <span>
              View Name
              <Box component="span" sx={{ color: "accent.fail" }}>
                *
              </Box>
            </span>
          }
          placeholder="Enter your view name"
          value={name}
          onChange={(e) => setName(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") {
              // Without this the Enter re-clicks the anchor button once focus returns to it, reopening the popover.
              e.preventDefault();
              handleSave();
            }
          }}
          autoFocus
          InputLabelProps={{
            sx: {
              fontSize: 12,
              fontWeight: 500,
              fontFamily: "'IBM Plex Sans', sans-serif",
              color: "text.secondary",
            },
          }}
          InputProps={{
            sx: {
              fontSize: 13,
              fontFamily: "'IBM Plex Sans', sans-serif",
              borderRadius: "4px",
            },
          }}
        />
      </Box>

      <Divider sx={{ mt: 1.5, mb: 0.5 }} />

      {/* Actions */}
      <Box
        sx={{
          display: "flex",
          justifyContent: "flex-end",
          gap: 1,
          px: 0.5,
          pb: 0.5,
        }}
      >
        <Button
          size="small"
          variant="outlined"
          onClick={handleClose}
          sx={{
            fontFamily: "'IBM Plex Sans', sans-serif",
            borderColor: "text.disabled",
            color: "text.primary",
          }}
        >
          Cancel
        </Button>
        <Button
          size="small"
          variant="contained"
          onClick={handleSave}
          disabled={!name.trim() || isLoading}
          sx={{
            fontFamily: "'IBM Plex Sans', sans-serif",
            ...(name.trim()
              ? {}
              : {
                  bgcolor: "text.disabled",
                  color: "background.paper",
                  "&:hover": { bgcolor: "text.disabled" },
                }),
            "&.Mui-disabled": {
              bgcolor: "text.disabled",
              color: "background.paper",
            },
          }}
        >
          Save view
        </Button>
      </Box>
    </Popover>
  );
};

SaveViewPopover.propTypes = {
  anchorEl: PropTypes.any,
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  onSave: PropTypes.func.isRequired,
  isLoading: PropTypes.bool,
  description: PropTypes.string,
  align: PropTypes.oneOf(["left", "right"]),
};

export default React.memo(SaveViewPopover);

import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import {
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  TextField,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import { readOpenLink } from "./openEnvParse";

/*
  Add an open environment (T29): paste one link. It becomes a Discovered ·
  Unsupported card with what could be read; it runs here only after adapter
  checks pass. A link we can't read makes no card.
*/
export default function AddOpenEnvironmentDialog({
  open,
  onClose,
  onAdd,
  nextId,
}) {
  const [link, setLink] = useState("");
  const [error, setError] = useState(null);
  useEffect(() => {
    if (open) {
      setLink("");
      setError(null);
    }
  }, [open]);
  const submit = () => {
    const res = readOpenLink(link, nextId);
    if (!res.ok) {
      setError(res.reason);
      return;
    }
    onAdd(res.entry);
  };
  return (
    <ClosableDialog open={open} onClose={onClose} fullWidth maxWidth="sm">
      <DialogTitle>
        <Typography sx={{ typography: "m2", fontWeight: 600 }}>
          Add open environment
        </Typography>
        <Typography sx={{ typography: "s2", color: "text.subtitle", mt: 0.25 }}>
          Shows as Discovered · Unsupported until adapter checks pass.
        </Typography>
      </DialogTitle>
      <DialogContent>
        <Box sx={{ pt: 0.5 }}>
          <Typography sx={{ typography: "s3", fontWeight: 600, mb: 0.5 }}>
            Paste an OpenReward or GitHub link
          </Typography>
          <TextField
            size="small"
            fullWidth
            autoFocus
            value={link}
            onChange={(e) => {
              setLink(e.target.value);
              setError(null);
            }}
            onKeyDown={(e) => e.key === "Enter" && link.trim() && submit()}
            placeholder="https://openreward.ai/environments/owner/name"
            inputProps={{ "aria-label": "Link" }}
          />
          {error && (
            <Typography
              role="alert"
              sx={{
                typography: "s2",
                color: "status.danger.fg",
                mt: 1.25,
              }}
            >
              {error}
            </Typography>
          )}
        </Box>
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={!link.trim()}
          onClick={submit}
        >
          Add
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}
AddOpenEnvironmentDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  onAdd: PropTypes.func.isRequired,
  nextId: PropTypes.string.isRequired,
};

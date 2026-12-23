import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  Typography,
} from "@mui/material";
import ClosableDialog from "../../components/ClosableDialog";
import { CopyButton } from "./RlParts";

const MONO = { fontFamily: "monospace", typography: "s2" };

/* One line of the new key: its name, the value, a copy button. */
function KeyLine({ label, value }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.5}
      sx={{ px: 1.5, minHeight: 40 }}
    >
      <Typography
        sx={{
          typography: "s2",
          color: "text.tertiary",
          width: 96,
          flexShrink: 0,
        }}
      >
        {label}
      </Typography>
      <Typography
        sx={{ ...MONO, flex: 1, minWidth: 0, wordBreak: "break-all" }}
      >
        {value}
      </Typography>
      <CopyButton value={value} label={`Copy ${label.toLowerCase()}`} />
    </Stack>
  );
}
KeyLine.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
};

/*
  A new trainer key, shown once. Only its masked form is kept, so this is the
  one chance to copy it; the command on the page has it filled in until the
  page is left.
*/
export function RlNewKeyDialog({ apiKey, secretKey, body, onClose }) {
  return (
    <ClosableDialog
      open
      onClose={onClose}
      PaperProps={{ sx: { maxWidth: 560, width: 1 } }}
    >
      <DialogTitle sx={{ typography: "m3", fontWeight: 600 }}>
        Copy your key now
      </DialogTitle>
      <DialogContent>
        <Typography sx={{ typography: "s2", color: "text.secondary", mb: 1.5 }}>
          {body ||
            "You won't see the secret again. It's also filled into the command on this page, and it works on every RL environment in this workspace."}
        </Typography>
        <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1 }}>
          <KeyLine label="API key" value={apiKey} />
          <Box sx={{ borderTop: 1, borderColor: "divider" }}>
            <KeyLine label="Secret key" value={secretKey} />
          </Box>
        </Box>
      </DialogContent>
      <DialogActions>
        <Button
          size="small"
          variant="contained"
          color="primary"
          onClick={onClose}
        >
          Done
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}
RlNewKeyDialog.propTypes = {
  apiKey: PropTypes.string.isRequired,
  secretKey: PropTypes.string.isRequired,
  /* The line above the key; dev's says which environments it works on. */
  body: PropTypes.string,
  onClose: PropTypes.func.isRequired,
};

/*
  Everything an engineer needs to connect the trainer, as one message to
  paste into chat or email. No key in it: they create their own on the page.
*/
export function RlSendToEngineerDialog({ message, onClose }) {
  const [copied, setCopied] = useState(false);
  return (
    <ClosableDialog
      open
      onClose={onClose}
      PaperProps={{ sx: { maxWidth: 640, width: 1 } }}
    >
      <DialogTitle sx={{ typography: "m3", fontWeight: 600 }}>
        Send to your engineer
      </DialogTitle>
      <DialogContent>
        <Typography sx={{ typography: "s2", color: "text.secondary", mb: 1.5 }}>
          Paste this into chat or email. No key in it: they create their own
          here.
        </Typography>
        <Box
          component="pre"
          sx={{
            m: 0,
            p: 1.5,
            border: 1,
            borderColor: "divider",
            borderRadius: 1,
            bgcolor: "background.neutral",
            typography: "s3",
            fontFamily: "monospace",
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
            maxHeight: 320,
            overflow: "auto",
          }}
        >
          {message}
        </Box>
      </DialogContent>
      <DialogActions>
        <Button
          size="small"
          variant="contained"
          color="primary"
          onClick={() => {
            navigator.clipboard?.writeText(message);
            setCopied(true);
            setTimeout(() => setCopied(false), 1800);
          }}
        >
          {copied ? "Copied" : "Copy message"}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}
RlSendToEngineerDialog.propTypes = {
  message: PropTypes.string.isRequired,
  onClose: PropTypes.func.isRequired,
};

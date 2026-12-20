import PropTypes from "prop-types";
import {
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import { replayBlockProps } from "src/utils/replay-block";
import { CopyButton } from "../../buildDrawer/starts/startBits";
import { MONO } from "../../buildDrawer/forms/formBits";
import { RL_COPY } from "./rl.constants";

const COPY = RL_COPY.dialog;

// One row of the key box: its name, the value, a copy button.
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
        {...replayBlockProps()}
        sx={{
          typography: "s2",
          fontFamily: MONO,
          flex: 1,
          minWidth: 0,
          wordBreak: "break-all",
        }}
      >
        {value}
      </Typography>
      <CopyButton
        value={value}
        label={`Copy ${label.toLowerCase()}`}
        // Beside the button, so the API key's tip never covers the secret's copy.
        placement="left"
        sx={{ p: 0.5, flexShrink: 0 }}
      />
    </Stack>
  );
}
KeyLine.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
};

/*
  A new trainer key, shown once: only its masked form can be read again. Or, when the
  create was refused, the backend's reason (a SAML-scoped session, say).
*/
export default function RlKeyDialog({ open, result, envName, onClose }) {
  const failed = Boolean(result?.error);
  return (
    <ClosableDialog
      open={open}
      onClose={onClose}
      fullWidth
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 560 } }}
    >
      <DialogTitle sx={{ typography: "m3", fontWeight: "fontWeightSemiBold" }}>
        {failed ? COPY.errorTitle : COPY.title}
      </DialogTitle>
      <DialogContent>
        {failed ? (
          <Typography sx={{ typography: "s2", color: "error.main" }}>
            {result.error}
          </Typography>
        ) : (
          result?.key && (
            <>
              <Typography
                sx={{ typography: "s2", color: "text.secondary", mb: 1.5 }}
              >
                {COPY.body(result.scope, envName)}
              </Typography>
              <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1 }}>
                <KeyLine label={COPY.apiKey} value={result.key.apiKey} />
                <Box sx={{ borderTop: 1, borderColor: "divider" }}>
                  <KeyLine
                    label={COPY.secretKey}
                    value={result.key.secretKey}
                  />
                </Box>
              </Box>
            </>
          )
        )}
      </DialogContent>
      <DialogActions sx={{ pb: 2 }}>
        <Button
          size="small"
          variant="contained"
          color="primary"
          onClick={onClose}
        >
          {COPY.done}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}
RlKeyDialog.propTypes = {
  open: PropTypes.bool,
  // {scope, key} once made, or {scope, error} when refused; kept while it fades out.
  result: PropTypes.object,
  envName: PropTypes.string,
  onClose: PropTypes.func.isRequired,
};

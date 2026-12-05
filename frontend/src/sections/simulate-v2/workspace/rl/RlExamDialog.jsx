import PropTypes from "prop-types";
import { useState } from "react";
import { Button, Stack, TextField, Typography } from "@mui/material";
import { ConfirmDialog } from "src/components/custom-dialog";
import { isHttpsAddress } from "../../_mock/rlRuns";

/* Score a model checkpoint on the test split through the address it answers
   on. We play a plain agent loop on the test split with that address, for
   this checkpoint and the earlier one, so the comparison is fair. */
export default function RlExamDialog({ run, initial = "", onClose, onScore }) {
  const [address, setAddress] = useState(initial);
  const [touched, setTouched] = useState(false);
  const valid = isHttpsAddress(address);
  return (
    <ConfirmDialog
      open
      onClose={onClose}
      PaperProps={{ sx: { maxWidth: 480 } }}
      title={`Score ${run.name} on test`}
      content={
        <Stack spacing={1.5}>
          <TextField
            autoFocus
            fullWidth
            size="small"
            label="The address your trained model answers on"
            placeholder="https://your-model.example.com/v1"
            value={address}
            error={touched && !valid}
            helperText={
              touched && !valid
                ? "Use an https address"
                : "https · OpenAI chat format"
            }
            onChange={(e) => setAddress(e.target.value)}
            onBlur={() => setTouched(true)}
            inputProps={{ "aria-label": "Model address" }}
          />
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            We run a plain agent loop on the test split with this address, for
            this and the earlier checkpoint, so the comparison is fair. It
            measures the model, not your full agent.
          </Typography>
        </Stack>
      }
      action={
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={!valid}
          onClick={() => {
            onScore(address.trim());
            onClose();
          }}
        >
          Score on test
        </Button>
      }
    />
  );
}
RlExamDialog.propTypes = {
  run: PropTypes.object.isRequired,
  initial: PropTypes.string,
  onClose: PropTypes.func.isRequired,
  onScore: PropTypes.func.isRequired,
};

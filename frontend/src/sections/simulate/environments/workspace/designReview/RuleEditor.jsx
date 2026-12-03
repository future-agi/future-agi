import PropTypes from "prop-types";
import { useId, useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import {
  MAX_RULE_LENGTH,
  REVIEW_COPY,
  RULE_COUNTER_FROM,
} from "./designReview.constants";

const linkSx = {
  typography: "s2",
  fontWeight: 600,
  textDecoration: "underline",
  color: "text.secondary",
};

export default function RuleEditor({ rule, busy, onSave, onCancel }) {
  const [text, setText] = useState(rule.text);
  const hintId = useId();
  const trimmed = text.trim();
  const tooLong = trimmed.length > MAX_RULE_LENGTH;
  const invalid = !trimmed || tooLong;
  let hint = "";
  if (!trimmed) hint = REVIEW_COPY.ruleEmpty;
  else if (tooLong) hint = REVIEW_COPY.ruleTooLong;
  else if (trimmed.length >= RULE_COUNTER_FROM)
    hint = REVIEW_COPY.ruleLength(trimmed.length);
  const save = () => {
    if (!busy && !invalid && trimmed !== rule.text) onSave(trimmed);
  };
  return (
    <Box sx={{ px: 1.5, py: 0.75 }}>
      <Stack direction="row" alignItems="center" spacing={1}>
        <TextField
          size="small"
          fullWidth
          autoFocus
          value={text}
          error={invalid}
          onChange={(event) => setText(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter") save();
            if (event.key === "Escape") onCancel();
          }}
          inputProps={{
            "aria-label": REVIEW_COPY.ruleLabel,
            "aria-describedby": hint ? hintId : undefined,
          }}
          sx={{ "& .MuiInputBase-input": { typography: "s2", py: 0.5 } }}
        />
        <Button
          size="small"
          variant="outlined"
          disabled={invalid || trimmed === rule.text || busy}
          onClick={save}
          sx={{ color: "text.primary", borderColor: "divider", flexShrink: 0 }}
        >
          {REVIEW_COPY.save}
        </Button>
        <ButtonBase onClick={onCancel} sx={{ ...linkSx, flexShrink: 0 }}>
          {REVIEW_COPY.cancel}
        </ButtonBase>
      </Stack>
      {hint && (
        <Typography
          id={hintId}
          role={invalid ? "alert" : undefined}
          sx={{
            typography: "s3",
            mt: 0.5,
            color: invalid ? "error.main" : "text.secondary",
          }}
        >
          {hint}
        </Typography>
      )}
    </Box>
  );
}

RuleEditor.propTypes = {
  rule: PropTypes.shape({ text: PropTypes.string.isRequired }).isRequired,
  busy: PropTypes.bool,
  onSave: PropTypes.func.isRequired,
  onCancel: PropTypes.func.isRequired,
};

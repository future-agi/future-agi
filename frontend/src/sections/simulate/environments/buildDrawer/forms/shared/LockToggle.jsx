import PropTypes from "prop-types";
import { IconButton, InputAdornment, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";

const COPY = {
  locked: "Secret. Stored encrypted and never shown. Click to make it visible.",
  open: "Visible. Shown as text on the agent and its environments. Click to make it a secret.",
};

/** The lock at the end of an env value field: locked is a secret, open is shown as text. */
export default function LockToggle({
  name,
  locked,
  onToggle,
  disabled = false,
}) {
  return (
    <InputAdornment position="end" sx={{ mr: -0.75 }}>
      <Tooltip title={locked ? COPY.locked : COPY.open} placement="top" arrow>
        <span>
          <IconButton
            size="small"
            disabled={disabled}
            aria-label={
              locked ? `Make ${name} visible` : `Make ${name} a secret`
            }
            onClick={() => onToggle(!locked)}
            sx={{ p: 0.5 }}
          >
            <Iconify
              icon={
                locked
                  ? "solar:lock-keyhole-linear"
                  : "solar:lock-keyhole-unlocked-linear"
              }
              width={16}
              sx={{ color: "text.secondary" }}
            />
          </IconButton>
        </span>
      </Tooltip>
    </InputAdornment>
  );
}

LockToggle.propTypes = {
  name: PropTypes.string.isRequired,
  locked: PropTypes.bool.isRequired,
  onToggle: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
};

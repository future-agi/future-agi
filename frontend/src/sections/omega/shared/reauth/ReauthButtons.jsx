import React from "react";
import PropTypes from "prop-types";
import Button from "@mui/material/Button";

/**
 * What a person can do to confirm it's them: one button, for some two.
 * `isPrimary`: the first one is the main thing to do where it stands.
 */
export default function ReauthButtons({
  action,
  secondaryAction,
  testId,
  isPrimary = false,
  variant = "outlined",
}) {
  return (
    <>
      {[action, secondaryAction].filter(Boolean).map((way, index) => (
        <Button
          key={index === 0 ? "first" : "second"}
          size="small"
          {...(isPrimary && index === 0
            ? { variant: "contained", color: "primary" }
            : { variant, color: "inherit" })}
          disabled={way.disabled}
          onClick={way.onClick}
          data-testid={index === 0 ? `${testId}-action` : `${testId}-other`}
          sx={{ flexShrink: 0 }}
        >
          {way.label}
        </Button>
      ))}
    </>
  );
}

const wayShape = PropTypes.shape({
  label: PropTypes.string.isRequired,
  onClick: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
});

ReauthButtons.propTypes = {
  action: wayShape,
  secondaryAction: wayShape,
  testId: PropTypes.string.isRequired,
  isPrimary: PropTypes.bool,
  variant: PropTypes.string,
};

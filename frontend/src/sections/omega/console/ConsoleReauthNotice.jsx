import React from "react";
import PropTypes from "prop-types";
import Button from "@mui/material/Button";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";

// The strip above an open Console that gets no more keys until the person
// confirms it's them. The Console stays as it is below, with what they typed.
export default function ConsoleReauthNotice({ text, action, secondaryAction }) {
  return (
    <Stack
      role="status"
      direction="row"
      spacing={2}
      alignItems="center"
      justifyContent="center"
      data-testid="omega-console-reauth-notice"
      sx={{
        flexShrink: 0,
        px: 2,
        py: 1,
        borderBottom: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
      }}
    >
      <Typography variant="s1" color="text.primary">
        {text}
      </Typography>
      {[action, secondaryAction].filter(Boolean).map((way, index) => (
        <Button
          key={index === 0 ? "first" : "second"}
          variant="outlined"
          color="inherit"
          size="small"
          disabled={way.disabled}
          onClick={way.onClick}
          data-testid={way.testId}
          sx={{ flexShrink: 0 }}
        >
          {way.label}
        </Button>
      ))}
    </Stack>
  );
}

const wayShape = PropTypes.shape({
  label: PropTypes.string.isRequired,
  onClick: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
  testId: PropTypes.string,
});

ConsoleReauthNotice.propTypes = {
  text: PropTypes.string.isRequired,
  action: wayShape.isRequired,
  secondaryAction: wayShape,
};

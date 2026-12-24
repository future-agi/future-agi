import React, { useEffect, useRef } from "react";
import PropTypes from "prop-types";
import { Alert, Button } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";

import { paths } from "src/routes/paths";

// A payment that did not go through: the reason stays on the page, with the
// way to another card. A message that disappears would leave neither.
export default function CardProblemNotice({ reason }) {
  const ref = useRef(null);

  useEffect(() => {
    ref.current?.scrollIntoView?.({ block: "center" });
  }, []);

  return (
    <Alert
      ref={ref}
      severity="error"
      data-testid="card-problem-notice"
      sx={{ mb: 3 }}
      action={
        <Button
          color="inherit"
          size="small"
          component={RouterLink}
          to={paths.dashboard.settings.billing}
          sx={{ whiteSpace: "nowrap" }}
        >
          Open billing
        </Button>
      }
    >
      {reason}
    </Alert>
  );
}

CardProblemNotice.propTypes = {
  reason: PropTypes.string.isRequired,
};

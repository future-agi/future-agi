import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";

import ReauthButtons from "./ReauthButtons";
import { useOmegaReauth } from "./reauthContext";

/**
 * The strip above a page that is open while Omega wants a confirmation. The
 * page stays as it is below, with its rows and what was typed. Nothing when
 * nothing is needed. `testId` tells a second one, in a drawer, from the page's.
 */
export default function ReauthNotice({ testId = "omega-reauth" }) {
  const { needed, copy, action, secondaryAction } = useOmegaReauth();
  if (!needed || !copy) return null;
  return (
    <Stack
      role="status"
      direction={{ xs: "column", sm: "row" }}
      spacing={{ xs: 1, sm: 2 }}
      alignItems="center"
      justifyContent="center"
      data-testid={`${testId}-notice`}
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
        {copy.notice}
      </Typography>
      <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1 }}>
        <ReauthButtons
          action={action}
          secondaryAction={secondaryAction}
          testId={testId}
        />
      </Box>
    </Stack>
  );
}

ReauthNotice.propTypes = { testId: PropTypes.string };

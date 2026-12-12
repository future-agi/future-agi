// "Updated 2m ago · Refresh": when this board was last read, and a way to read
// it again now.
import React from "react";
import PropTypes from "prop-types";
import { Button, Stack, Typography } from "@mui/material";
import { agoText } from "./relativeTime";

export default function UpdatedLine({ updatedAt, fetching, onRefresh }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={0.5}
      data-testid="leaderboard-updated"
    >
      <Typography typography="s3" color="text.tertiary">
        {updatedAt ? `Updated ${agoText(updatedAt)}` : "Not read yet"}
        {" · "}
      </Typography>
      <Button
        size="small"
        variant="text"
        disabled={fetching}
        onClick={onRefresh}
        data-testid="leaderboard-refresh"
        sx={{ minWidth: 0, p: 0, typography: "s3" }}
      >
        {fetching ? "Refreshing…" : "Refresh"}
      </Button>
    </Stack>
  );
}

UpdatedLine.propTypes = {
  updatedAt: PropTypes.number,
  fetching: PropTypes.bool,
  onRefresh: PropTypes.func.isRequired,
};

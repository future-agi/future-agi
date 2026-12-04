import PropTypes from "prop-types";
import { useState } from "react";
import { Box, Button, Stack, Typography } from "@mui/material";
import { catalogueOfEnv, subsetLineOf } from "../_mock/catalogue";

/*
  A run on a benchmark release (T26, D23): the official score is the
  benchmark's own grader and nothing else moves it. Our evaluations are a
  separate, optional block. Renders nothing for any other environment.
*/
export default function BenchmarkScore({ env, passed, total }) {
  const [ran, setRan] = useState(false);
  const entry = catalogueOfEnv(env);
  const b = entry?.benchmark;
  if (!b || !total) return null;
  const pct = Math.round((passed / total) * 100);
  const subset = subsetLineOf(entry);
  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        mb: 2,
      }}
    >
      <Box sx={{ px: 1.5, py: 1 }}>
        <Typography sx={{ typography: "s2", fontWeight: 600 }}>
          {`Official score ${pct}% (${passed} of ${total}) · ${b.name} grader @ ${b.pin}`}
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {[
            `Release ${entry.release.version}`,
            subset,
            b.note,
          ]
            .filter(Boolean)
            .join(" · ")}
        </Typography>
      </Box>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{ px: 1.5, py: 1, borderTop: "1px solid", borderColor: "divider" }}
      >
        <Box flex={1} minWidth={0}>
          <Typography
            sx={{ typography: "s3", fontWeight: 600, color: "text.secondary" }}
          >
            Our evaluations (optional)
          </Typography>
          {ran && (
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              Queued · shown apart from the official score
            </Typography>
          )}
        </Box>
        <Button
          size="small"
          variant="outlined"
          disabled={ran}
          onClick={() => setRan(true)}
          sx={{ flexShrink: 0, color: "text.primary", borderColor: "divider" }}
        >
          Run our evaluations
        </Button>
      </Stack>
    </Box>
  );
}
BenchmarkScore.propTypes = {
  env: PropTypes.object,
  passed: PropTypes.number,
  total: PropTypes.number,
};

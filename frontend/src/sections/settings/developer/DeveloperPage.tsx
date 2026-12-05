import { Link as RouterLink } from "react-router-dom";
import { Box, Button, Link, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import PageHeader from "src/components/page-header";
import { paths } from "src/routes/paths";
import SettingsAsCodeSection from "./settings-as-code/SettingsAsCodeSection";

const DOCS_URL = "https://docs.futureagi.com";

export default function DeveloperPage() {
  return (
    <Box>
      <PageHeader
        title="Developer"
        description="Build and run environments, run evals and tracing, and reach RL endpoints, from your terminal, your code, CI or your own agent."
        actions={
          <Button
            size="small"
            variant="outlined"
            href={DOCS_URL}
            target="_blank"
            rel="noopener noreferrer"
            endIcon={<Iconify icon="solar:arrow-right-up-linear" width={14} />}
          >
            Docs
          </Button>
        }
      />

      <Typography sx={{ typography: "s1", color: "text.tertiary" }}>
        New here?{" "}
        <Link
          component={RouterLink}
          to={paths.dashboard.getstarted}
          underline="always"
          sx={{ color: "text.secondary" }}
        >
          Get started
        </Link>{" "}
        walks you through your first run.
      </Typography>

      <Stack spacing={4} sx={{ mt: 3 }}>
        <SettingsAsCodeSection />
      </Stack>
    </Box>
  );
}

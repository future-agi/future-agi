import { useState } from "react";
import { Link as RouterLink } from "react-router-dom";
import { Box, Button, Link, Stack, Typography } from "@mui/material";

import { useClientLibraries } from "src/api/developer/clientLibraries";
import Iconify from "src/components/iconify";
import PageHeader from "src/components/page-header";
import { paths } from "src/routes/paths";
import ClientLibrariesSection from "./ClientLibrariesSection";
import ClientMigrationDrawer from "./ClientMigrationDrawer";
import ClientNoticeBanner from "./ClientNoticeBanner";
import SettingsAsCodeSection from "./settings-as-code/SettingsAsCodeSection";

const DOCS_URL = "https://docs.futureagi.com";

export default function DeveloperPage() {
  const [guideOpen, setGuideOpen] = useState(false);
  const { data, isLoading, isError, refetch } = useClientLibraries();

  const notice = data?.notice ?? null;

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

      <ClientNoticeBanner
        notice={notice}
        onOpenGuide={() => setGuideOpen(true)}
      />

      <Stack spacing={4} sx={{ mt: 3 }}>
        <ClientLibrariesSection
          clients={data?.clients ?? []}
          registry={data?.registry ?? []}
          windowDays={data?.window_days}
          isLoading={isLoading}
          isError={isError}
          onRetry={() => refetch()}
        />
        <SettingsAsCodeSection />
      </Stack>

      <ClientMigrationDrawer
        open={guideOpen}
        notice={notice}
        onClose={() => setGuideOpen(false)}
      />
    </Box>
  );
}

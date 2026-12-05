import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { Box, Button, Stack, Typography, IconButton } from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { paths } from "src/routes/paths";
import { BROWSE_COPY } from "./prebuiltEnvironments.constants";
import ReleaseGallery from "src/pages/dashboard/harness/ReleaseGallery";
import ViewerLock from "./components/ViewerLock";
import useSimulationAccess from "./hooks/useSimulationAccess";
import ImportBenchmarkDialog from "./benchmarks/ImportBenchmarkDialog";
import { BENCHMARK_COPY } from "./benchmarks/benchmarkCopy";

/**
 * Prebuilt environments: only released environments, each sealed with a proved suite, so every
 * "use" here goes through adaptation and becomes a release-backed composition.
 */
export default function PrebuiltEnvironmentsBrowse() {
  const navigate = useNavigate();
  const { canEdit } = useSimulationAccess();
  const [importOpen, setImportOpen] = useState(false);

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        minHeight: 0,
      }}
    >
      <Stack
        direction="row"
        alignItems="flex-start"
        spacing={1.5}
        sx={{
          px: 2,
          py: 2,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <CustomTooltip show arrow size="small" title={BROWSE_COPY.backTooltip}>
          <IconButton
            aria-label={BROWSE_COPY.backTooltip}
            size="small"
            onClick={() => navigate(paths.dashboard.simulate.environments.root)}
            sx={{ mt: 0.25 }}
          >
            <Iconify icon="solar:alt-arrow-left-linear" width={18} />
          </IconButton>
        </CustomTooltip>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography
            sx={{ typography: "m2", fontWeight: "fontWeightSemiBold" }}
          >
            {BROWSE_COPY.title}
          </Typography>
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {BROWSE_COPY.subtitle}
          </Typography>
        </Box>
        <ViewerLock locked={!canEdit} title={BENCHMARK_COPY.viewerImport}>
          <Button
            size="small"
            variant="outlined"
            disabled={!canEdit}
            startIcon={<Iconify icon="solar:import-linear" width={15} />}
            onClick={() => setImportOpen(true)}
            sx={{
              flexShrink: 0,
              color: "text.primary",
              borderColor: "divider",
            }}
          >
            {BENCHMARK_COPY.importButton}
          </Button>
        </ViewerLock>
      </Stack>
      <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2 }}>
        <ReleaseGallery
          empty={
            <Typography
              sx={{
                typography: "s2",
                color: "text.subtitle",
                py: 6,
                textAlign: "center",
              }}
            >
              {BROWSE_COPY.emptyLibrary}
            </Typography>
          }
        />
      </Box>
      {importOpen && (
        <ImportBenchmarkDialog
          open={importOpen}
          onClose={() => setImportOpen(false)}
        />
      )}
    </Box>
  );
}

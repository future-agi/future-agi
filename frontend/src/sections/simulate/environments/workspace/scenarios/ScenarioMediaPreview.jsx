import PropTypes from "prop-types";
import { useState } from "react";
import {
  Alert,
  Box,
  Button,
  Chip,
  DialogContent,
  DialogTitle,
  Stack,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import {
  HELD_OUT_SPLIT_NOTICE,
  getMaterializationSummary,
} from "./scenarioMaterialization";

const SECTION_HEAD_SX = {
  typography: "s1",
  fontWeight: "fontWeightSemiBold",
  color: "text.secondary",
  mb: 1,
};

export function HeldOutSplitBanner() {
  return (
    <Alert
      severity="info"
      variant="outlined"
      icon={<Iconify icon="solar:lock-keyhole-linear" width={18} />}
      data-testid="scenario-heldout-banner"
    >
      {HELD_OUT_SPLIT_NOTICE}
    </Alert>
  );
}

export function ScenarioMediaPreview({ url, kind, title }) {
  const [zoomOpen, setZoomOpen] = useState(false);

  if (!url || (kind !== "image" && kind !== "audio")) {
    return null;
  }

  if (kind === "audio") {
    return (
      <Box data-testid="scenario-media-preview">
        <Typography sx={SECTION_HEAD_SX}>Media preview</Typography>
        <Box
          sx={{
            p: 1.5,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
            bgcolor: "background.neutral",
          }}
        >
          <Stack spacing={1}>
            <Stack direction="row" spacing={0.75} alignItems="center">
              <Iconify icon="solar:volume-loud-linear" width={16} />
              <Typography
                variant="caption"
                color="text.secondary"
                fontWeight={600}
              >
                Audio input
              </Typography>
            </Stack>
            <Box
              component="audio"
              controls
              preload="metadata"
              src={url}
              data-testid="scenario-drawer-audio"
              sx={{ width: "100%" }}
            />
          </Stack>
        </Box>
      </Box>
    );
  }

  const altText = title || "Scenario media preview";

  return (
    <Box data-testid="scenario-media-preview">
      <Typography sx={SECTION_HEAD_SX}>Media preview</Typography>
      <Box
        sx={{
          p: 1.25,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "8px",
          bgcolor: "background.paper",
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          sx={{ mb: 1 }}
        >
          <Typography variant="caption" color="text.secondary" fontWeight={600}>
            Visual input
          </Typography>
          <Button
            size="small"
            variant="outlined"
            onClick={() => setZoomOpen(true)}
            startIcon={
              <Iconify icon="solar:magnifier-zoom-in-linear" width={14} />
            }
          >
            Zoom
          </Button>
        </Stack>
        <Box
          sx={{
            borderRadius: 0.75,
            overflow: "hidden",
            bgcolor: "background.neutral",
            border: "1px solid",
            borderColor: "divider",
          }}
        >
          <Box
            component="img"
            src={url}
            alt={altText}
            data-testid="scenario-drawer-image"
            onClick={() => setZoomOpen(true)}
            sx={{
              display: "block",
              width: "100%",
              maxHeight: 320,
              objectFit: "contain",
              cursor: "zoom-in",
            }}
          />
        </Box>
      </Box>

      <ClosableDialog
        open={zoomOpen}
        onClose={() => setZoomOpen(false)}
        closeLabel="Close zoom preview"
        maxWidth="lg"
        fullWidth
        data-testid="scenario-media-zoom-modal"
      >
        <DialogTitle>
          <Typography
            noWrap
            sx={{ typography: "m2", fontWeight: "fontWeightSemiBold" }}
          >
            {altText}
          </Typography>
        </DialogTitle>
        <DialogContent dividers>
          <Box
            component="img"
            src={url}
            alt={altText}
            data-testid="scenario-drawer-image-zoomed"
            sx={{
              display: "block",
              width: "100%",
              maxHeight: "78vh",
              objectFit: "contain",
              bgcolor: "background.neutral",
              borderRadius: 1,
            }}
          />
        </DialogContent>
      </ClosableDialog>
    </Box>
  );
}

ScenarioMediaPreview.propTypes = {
  url: PropTypes.string,
  kind: PropTypes.string,
  title: PropTypes.string,
};

export function ScenarioMaterializationCard({
  materializationSpec,
  heldOut = false,
  split = "",
}) {
  const summary = getMaterializationSummary(materializationSpec, {
    heldOut,
    split,
  });
  if (!summary) return null;

  const metaParts = [
    summary.typeLabel,
    summary.family || summary.domain,
    summary.languages.length > 0 ? summary.languages.join(", ") : "",
  ].filter(Boolean);

  return (
    <Box data-testid="scenario-materialization-section">
      <Typography sx={SECTION_HEAD_SX}>Materialization & edge cases</Typography>
      <Box
        sx={{
          p: 1.5,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "8px",
          bgcolor: "background.paper",
        }}
      >
        <Stack spacing={1.25}>
          {metaParts.length > 0 && (
            <Stack
              direction="row"
              spacing={0.75}
              alignItems="center"
              flexWrap="wrap"
              useFlexGap
            >
              {metaParts.map((part) => (
                <Chip
                  key={part}
                  size="small"
                  variant="outlined"
                  label={part}
                />
              ))}
            </Stack>
          )}
          {summary.mutations.length > 0 && (
            <Box>
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ display: "block", mb: 0.75 }}
              >
                Edge-case mutation operators
              </Typography>
              <Stack
                direction="row"
                spacing={0.75}
                flexWrap="wrap"
                useFlexGap
              >
                {summary.mutations.map((label) => (
                  <Chip
                    key={label}
                    size="small"
                    variant="outlined"
                    color="primary"
                    label={label}
                    data-testid="scenario-mutation-chip"
                    sx={{ fontFamily: "monospace" }}
                  />
                ))}
              </Stack>
            </Box>
          )}
        </Stack>
      </Box>
    </Box>
  );
}

ScenarioMaterializationCard.propTypes = {
  materializationSpec: PropTypes.object,
  heldOut: PropTypes.bool,
  split: PropTypes.string,
};

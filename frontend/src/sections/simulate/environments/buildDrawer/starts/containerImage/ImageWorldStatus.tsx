import { type RefObject } from "react";
import { Alert, Box, Button, Stack } from "@mui/material";
import { OUTLINED_BTN_SX } from "../../drawerStyles";
import { PublishedWorldBanner } from "../containerImageBits";
import { type ImageWorld, isBuilding, isPublished } from "./imageWorldRules";

/** What became of the last build from this image: published, still going, or stopped. */
export default function ImageWorldStatus({
  world,
  bannerRef,
  onReinspect,
  onOpenEnvironment,
}: {
  world: ImageWorld;
  bannerRef: RefObject<HTMLDivElement>;
  onReinspect: () => void;
  onOpenEnvironment: () => void;
}) {
  const hasEnvironment = Boolean(world.design_job_id);
  if (isPublished(world)) {
    return (
      <Stack spacing={1}>
        <PublishedWorldBanner
          ref={bannerRef}
          world={world}
          onReinspect={onReinspect}
        />
        {hasEnvironment && (
          <Box>
            <Button
              size="small"
              variant="outlined"
              onClick={onOpenEnvironment}
              sx={OUTLINED_BTN_SX}
            >
              Open environment
            </Button>
          </Box>
        )}
      </Stack>
    );
  }
  if (!hasEnvironment) return null;
  if (isBuilding(world)) {
    return (
      <Alert
        severity="info"
        action={
          <Button
            variant="outlined"
            size="small"
            color="inherit"
            onClick={onOpenEnvironment}
          >
            Open environment
          </Button>
        }
      >
        This environment is currently building in your workspace.
      </Alert>
    );
  }
  if (world.status !== "inspected") return null;
  return (
    <Alert
      severity="warning"
      action={
        <Button
          variant="outlined"
          size="small"
          color="inherit"
          onClick={onOpenEnvironment}
        >
          Last build stopped — open it
        </Button>
      }
    >
      The previous build did not finish. Open it to continue, or start a new
      build below.
    </Alert>
  );
}

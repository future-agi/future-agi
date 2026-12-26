import {
  Alert,
  AlertTitle,
  Button,
  Link,
  Stack,
  Typography,
} from "@mui/material";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { BUILD_PARAM } from "../buildDrawer/buildDraft";
import { BUILD_STATUS } from "../myEnvironments.constants";
import { HANDOFF_COPY, KIND_NOUN } from "./reviewCopy";
import type {
  DatasetPreselect,
  Handoff,
  ObservePreselect,
} from "./sourcePanel";

export interface BlockedHandoffAlertProps {
  handoff: Handoff;
  buildStatus?: string | null;
  lockReason?: string | null;
  onOpenOverview?: () => void;
  onDismiss?: () => void;
}

const describeHandoffItems = (handoff: Handoff): string => {
  if (handoff.source === "observe") {
    const pre = handoff.preselected as ObservePreselect | null;
    const noun = (pre?.kind && KIND_NOUN[pre.kind]) ?? "item";
    const count = pre?.ids?.length ?? 0;
    if (count > 0) {
      return `${count.toLocaleString("en-US")} selected ${noun}${count === 1 ? "" : "s"}`;
    }
    return `your selected ${noun}s`;
  }
  if (handoff.source === "dataset") {
    const pre = handoff.preselected as DatasetPreselect | null;
    const count = pre?.rowIds?.length ?? 0;
    if (count > 0 && !pre?.selectedAllRows) {
      return `${count.toLocaleString("en-US")} selected dataset ${count === 1 ? "row" : "rows"}`;
    }
    return "your selected dataset rows";
  }
  return "your scenarios";
};

export default function BlockedHandoffAlert({
  handoff,
  buildStatus = null,
  lockReason = null,
  onOpenOverview,
  onDismiss,
}: BlockedHandoffAlertProps) {
  const itemLabel = describeHandoffItems(handoff);
  const body =
    buildStatus === BUILD_STATUS.FAILED
      ? HANDOFF_COPY.blockedFailedBody(itemLabel)
      : buildStatus === BUILD_STATUS.BUILDING
        ? HANDOFF_COPY.blockedBuildingBody(itemLabel)
        : lockReason
          ? HANDOFF_COPY.blockedLockedBody(itemLabel, lockReason)
          : HANDOFF_COPY.blockedFailedBody(itemLabel);

  const buildNewHref = `${paths.dashboard.simulate.environments.root}?${BUILD_PARAM}=1`;

  return (
    <Alert
      severity="warning"
      onClose={onDismiss}
      data-testid="blocked-handoff-alert"
      sx={{ mb: 2, flexShrink: 0 }}
    >
      <AlertTitle>{HANDOFF_COPY.blockedTitle(itemLabel)}</AlertTitle>
      <Stack spacing={1}>
        <Typography sx={{ typography: "s2", color: "inherit" }}>
          {body}
        </Typography>
        <Stack
          direction="row"
          spacing={1.5}
          alignItems="center"
          flexWrap="wrap"
          useFlexGap
        >
          {onOpenOverview ? (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={onOpenOverview}
            >
              {HANDOFF_COPY.goToOverview}
            </Button>
          ) : null}
          {buildStatus === BUILD_STATUS.FAILED ||
          buildStatus === BUILD_STATUS.BUILDING ? (
            <Link
              component={RouterLink}
              href={buildNewHref}
              color="inherit"
              underline="always"
              typography="s2"
            >
              {HANDOFF_COPY.buildNewEnvironment}
            </Link>
          ) : null}
        </Stack>
      </Stack>
    </Alert>
  );
}

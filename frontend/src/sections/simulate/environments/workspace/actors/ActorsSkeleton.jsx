import PropTypes from "prop-types";
import { Box, Skeleton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import SectionCard from "../../components/SectionCard";
import { ACTORS_COPY } from "./actors.constants";
import { withClassicDensity } from "src/theme/classic-density";

const C = ACTORS_COPY.worldActors;
const L = ACTORS_COPY.limits;

const VISUALLY_HIDDEN = {
  position: "absolute",
  width: "1px",
  height: "1px",
  overflow: "hidden",
  clip: "rect(0 0 0 0)",
  whiteSpace: "nowrap",
};

// Sized to an ActorRow with no Wants line so a short cast doesn't jump on load.
function RowSkeleton({ locked }) {
  return (
    <Stack
      direction="row"
      spacing={1.5}
      alignItems="center"
      sx={{ px: 1.5, py: 1 }}
    >
      <Skeleton
        variant="rounded"
        width={28}
        height={28}
        sx={{ flexShrink: 0, borderRadius: "6px" }}
      />
      <Stack flex={1} minWidth={0}>
        <Skeleton
          variant="rounded"
          width="30%"
          height={12}
          sx={{ my: "4px" }}
        />
        <Skeleton
          variant="rounded"
          width="60%"
          height={10}
          sx={{ my: "3px" }}
        />
      </Stack>
      <Skeleton
        variant="rounded"
        width={72}
        height={16}
        sx={{ borderRadius: "6px" }}
      />
      {!locked && (
        <>
          <Skeleton
            variant="rounded"
            width={24}
            height={24}
            sx={{ borderRadius: "6px" }}
          />
          <Skeleton
            variant="rounded"
            width={24}
            height={24}
            sx={{ borderRadius: "6px" }}
          />
        </>
      )}
    </Stack>
  );
}

RowSkeleton.propTypes = { locked: PropTypes.bool };

function GroupSkeleton({ title, about, locked, addWidth, children }) {
  return (
    <SectionCard
      title={title}
      subtitle={about}
      sx={{ mb: 2 }}
      action={
        !locked && (
          <Skeleton
            variant="rounded"
            width={addWidth}
            height={28}
            sx={{ flexShrink: 0, borderRadius: "6px" }}
          />
        )
      }
    >
      <Stack
        divider={
          <Box sx={{ borderBottom: "1px solid", borderColor: "divider" }} />
        }
      >
        {children}
      </Stack>
    </SectionCard>
  );
}

GroupSkeleton.propTypes = {
  title: PropTypes.string,
  about: PropTypes.string,
  locked: PropTypes.bool,
  addWidth: PropTypes.number,
  children: PropTypes.node,
};

// The Limits panel as it first shows, closed, so it doesn't pop in under the cast.
function LimitsSkeleton() {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1}
      sx={{
        px: 1.5,
        py: 0.75,
        minHeight: 36,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        bgcolor: "background.paper",
      }}
    >
      <Iconify
        icon="solar:alt-arrow-right-linear"
        width={16}
        sx={{ flexShrink: 0, color: "text.tertiary" }}
      />
      <Box sx={{ minWidth: 0, flex: 1 }}>
        <Typography
          component="div"
          sx={{ typography: "s1_2", fontWeight: "fontWeightMedium" }}
        >
          {L.title}
        </Typography>
        <Typography
          component="div"
          sx={{ typography: "s3", color: "text.secondary" }}
        >
          {L.subtitle}
        </Typography>
      </Box>
      <Skeleton
        variant="rounded"
        width={64}
        height={10}
        sx={{ flexShrink: 0 }}
      />
    </Stack>
  );
}

function ActorsSkeleton({ locked = false }) {
  return (
    <Box aria-busy="true" sx={{ p: 2 }}>
      <Box role="status" sx={VISUALLY_HIDDEN}>
        {C.loading}
      </Box>
      <Typography
        sx={{ typography: "s2", color: "text.secondary", maxWidth: 780, mb: 2 }}
      >
        {C.intro}
      </Typography>
      <GroupSkeleton
        title={C.title}
        about={C.inThisEnvironment}
        locked={locked}
        addWidth={140}
      >
        <RowSkeleton locked={locked} />
        <RowSkeleton locked={locked} />
      </GroupSkeleton>
      <LimitsSkeleton />
    </Box>
  );
}

ActorsSkeleton.propTypes = {
  locked: PropTypes.bool,
};

// Loading states keep their pre-density look (8px spacing).
export default withClassicDensity(ActorsSkeleton);

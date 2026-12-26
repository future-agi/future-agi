import { useState } from "react";
import { Alert, Box, Button, Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import {
  containerImageRuntimeLabel,
  formatInspectDate,
  shortImageDigest,
} from "src/api/simulate-environments/containerImageWorlds";
import { BTN_SX, T12, T13 } from "../../drawerStyles";
import { MONO } from "../../forms/bits/mono";
import { StartCard } from "../startBits";
import CardRow from "./CardRow";
import WorldDetails from "./WorldDetails";
import {
  hasWorldDetails,
  isLockedBenchmark,
  plural,
  seededTablesOf,
} from "./readyWorldText";
import type { ContainerImage, ReadyWorld } from "./readyWorld.types";

// How many of a list the summary shows before "N more".
const SHOWN = 4;

const firstOf = (items: string[], none: string) =>
  items.length > SHOWN
    ? `${items.slice(0, SHOWN).join(", ")} and ${items.length - SHOWN} more`
    : items.join(", ") || none;

const sourceLabelOf = (world: ReadyWorld) => {
  if (world.benchmarkRelease) return "Public benchmark";
  return world.containerImage
    ? "Private container image"
    : "Future AGI catalogue";
};

function LockNote({ world }: { world: ReadyWorld }) {
  if (world.lock) {
    return (
      <Alert
        severity="info"
        icon={<Iconify icon="solar:lock-keyhole-linear" width={16} />}
      >
        Locked release · Train {world.lock.train} · Test {world.lock.test}{" "}
        tasks. The source tasks and scoring checks are fixed.
        {isLockedBenchmark(world)
          ? " Copy to edit creates an unlocked private copy."
          : " Customize creates an unlocked private copy."}
      </Alert>
    );
  }
  if (!world.copyOf) return null;
  return (
    <Alert severity="info">
      This is an unlocked private copy. Its scores have a separate baseline from
      the source release.
    </Alert>
  );
}

function WorldIntro({ world }: { world: ReadyWorld }) {
  return (
    <Box>
      {world.tagline && (
        <Typography sx={{ ...T13 }}>{world.tagline}</Typography>
      )}
      <Typography sx={{ ...T12, color: "text.secondary", mt: 0.5 }}>
        {`${sourceLabelOf(world)} · release ${world.digest.slice(7, 19)} · ${world.suite.name}`}
      </Typography>
      {world.exampleRequests[0] && (
        <Typography
          sx={{
            ...T13,
            mt: 1.25,
            pl: 1.5,
            borderLeft: "2px solid",
            borderColor: "divider",
            color: "text.secondary",
          }}
        >
          {`"${world.exampleRequests[0]}"`}
        </Typography>
      )}
    </Box>
  );
}

function ImageRows({ image }: { image: ContainerImage }) {
  const inspectedDate = image.inspectedAt
    ? formatInspectDate(image.inspectedAt)
    : null;
  const runtimeLabel = image.runtime
    ? containerImageRuntimeLabel(image.runtime)
    : null;
  return (
    <>
      {image.digest && (
        <CardRow label="Image digest">
          <Tooltip arrow title={image.imageRef || image.digest}>
            <Typography
              component="span"
              tabIndex={0}
              sx={{ ...T13, fontFamily: MONO, display: "inline-block" }}
            >
              {shortImageDigest(image.digest)}
            </Typography>
          </Tooltip>
        </CardRow>
      )}
      {runtimeLabel && <CardRow label="Runtime">{runtimeLabel}</CardRow>}
      {inspectedDate && <CardRow label="Inspected">{inspectedDate}</CardRow>}
    </>
  );
}

function WorldSummary({ world }: { world: ReadyWorld }) {
  return (
    <StartCard title="In this world">
      <CardRow label="Records">
        {firstOf(
          seededTablesOf(world).map(([t, n]) => `${t.replace(/_/g, " ")} ${n}`),
          "None seeded",
        )}
      </CardRow>
      <CardRow label="Tools">
        {firstOf(
          world.toolList.map((t) => t.name),
          "None",
        )}
      </CardRow>
      <CardRow label="Rules">
        {`${plural(world.rules.length, "rule")} for the agent, each graded`}
      </CardRow>
      {world.apps.length > 0 && (
        <CardRow label="Apps">
          {world.apps
            .map((a) => `${a.label} (${plural(a.records, "record")})`)
            .join(" · ")}
        </CardRow>
      )}
      <CardRow label={isLockedBenchmark(world) ? "Tasks" : "Scenarios"}>
        {`${world.scenarioCount} in the base suite, each proved on this world`}
      </CardRow>
      {world.containerImage && <ImageRows image={world.containerImage} />}
    </StartCard>
  );
}

interface WorldTabProps {
  world: ReadyWorld;
  onUse: () => void;
  onCustomize: () => void;
}

/** What the environment is, in one line each, and its sections in full on request. */
export default function WorldTab({ world, onUse, onCustomize }: WorldTabProps) {
  const [details, setDetails] = useState(false);
  const hasDetails = hasWorldDetails(world);
  return (
    <Stack spacing={2}>
      <LockNote world={world} />
      <WorldIntro world={world} />
      <WorldSummary world={world} />

      {hasDetails && (
        <Button
          size="small"
          color="inherit"
          onClick={() => setDetails((d) => !d)}
          endIcon={
            <Iconify
              icon={
                details
                  ? "solar:alt-arrow-up-linear"
                  : "solar:alt-arrow-down-linear"
              }
              width={13}
            />
          }
          sx={{ ...BTN_SX, alignSelf: "flex-start", color: "text.secondary" }}
        >
          {details ? "Hide details" : "Show details"}
        </Button>
      )}
      {hasDetails && details && <WorldDetails world={world} />}

      <Stack
        direction="row"
        justifyContent="flex-end"
        spacing={1}
        sx={{ pt: 0.5 }}
      >
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={onCustomize}
          sx={{ ...BTN_SX, borderColor: "divider" }}
        >
          {isLockedBenchmark(world) ? "Copy to edit" : "Customize"}
        </Button>
        <Button
          size="small"
          variant="contained"
          color="primary"
          onClick={onUse}
          endIcon={<Iconify icon="solar:arrow-right-linear" width={13} />}
          sx={BTN_SX}
        >
          Use with my agent
        </Button>
      </Stack>
    </Stack>
  );
}

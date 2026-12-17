import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Skeleton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { useLiveRead } from "./liveApi";
import { MapView } from "../ConversationMap";
import { semanticCloud } from "../conversationLayout";

// The Explore card "What do the clusters look like?": the map at card
// size (6 to 12 labels, two Show me links, a range pill and Play), with
// its answer line, how to read it, how many dots it draws and a way to the
// full view. It reads the same map as View › Map, once it scrolls into
// view, so an overview that never reaches it reads no map.

const MAPPED = ["want", "short", "feel"];
const DAY = 86400000;
const CAPTION =
  "Position = how similar conversations are. Axes have no units.";

// The map's one-line answer, its bad part after a red dot.
export function AnswerLine({ answer }) {
  const text = answer?.text ?? "";
  if (!text) return null;
  const bad = answer.bad && text.includes(answer.bad) ? answer.bad : null;
  if (!bad) return <Typography variant="s1">{text}</Typography>;
  const [before, ...rest] = text.split(bad);
  return (
    <Typography variant="s1">
      {before}
      <Box component="span" sx={{ color: "error.main", fontWeight: 500 }}>
        ● {bad}
      </Box>
      {rest.join(bad)}
    </Typography>
  );
}

AnswerLine.propTypes = {
  answer: PropTypes.shape({ text: PropTypes.string, bad: PropTypes.string }),
};

// Starts once the card is near the screen (at once where that can't be
// told).
function useNearScreen() {
  const ref = useRef(null);
  const [near, setNear] = useState(false);
  useEffect(() => {
    if (near) return undefined;
    const node = ref.current;
    if (!node || typeof IntersectionObserver === "undefined") {
      setNear(true);
      return undefined;
    }
    const watch = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) setNear(true);
      },
      { rootMargin: "200px" },
    );
    watch.observe(node);
    return () => watch.disconnect();
  }, [near]);
  return [ref, near];
}

export default function MapCard({
  projectId,
  lens,
  lensName,
  end,
  canWrite = false,
  onOpenFull,
  onOpenTopic,
  onNavigate,
}) {
  const [ref, near] = useNearScreen();
  const grouping = MAPPED.includes(lens) ? lens : "want";
  const start = new Date(Date.parse(end) - 14 * DAY).toISOString();
  const read = useLiveRead(
    "map",
    { project_id: projectId, lens: grouping, start, end, max_points: 6000 },
    near,
  );
  const payload = read.data;
  const meta = payload?.meta;
  const model = useMemo(() => semanticCloud(payload, 7), [payload]);
  const drawable = meta?.state === "ok" && model.total > 0;
  // A map that can't be drawn (none laid out, still sorting) leaves the
  // card out, as the full view says why.
  if (near && !read.isLoading && !read.isError && !drawable) return null;
  const one = meta?.unit_label?.one ?? "session";
  const many = meta?.unit_label?.many ?? "sessions";
  const thisWeek = (payload?.points ?? []).filter((p) => p.day >= 7).length;
  const spp = meta?.sessions_per_point ?? 1;
  const note = [
    `${formatCount(thisWeek)} dots`,
    spp > 1 ? `each ≈ ${formatCount(spp)} ${many}` : `each is one ${one}`,
    "refreshed nightly",
  ].join(" · ");
  const grouped = meta?.lens_label || lensName || "What users want";
  return (
    <Box
      ref={ref}
      component="section"
      aria-labelledby="map-card-title"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        p: 1.5,
      }}
    >
      <Stack gap={0.5} sx={{ mb: 1 }}>
        <Stack direction="row" alignItems="baseline" gap={1}>
          <Typography id="map-card-title" variant="m3" component="h3">
            What do the clusters look like?
          </Typography>
          <Typography variant="s3" color="text.secondary">
            {grouped} · this week
          </Typography>
        </Stack>
        {drawable && <AnswerLine answer={meta.answer} />}
        <Typography variant="s3" color="text.secondary">
          {CAPTION}
        </Typography>
      </Stack>
      {drawable ? (
        <MapView
          model={model}
          shown={model.groups.map((g) => g.topic)}
          projectId={projectId}
          size="card"
          canWrite={canWrite}
          onOpenTopic={onOpenTopic}
          onNavigate={onNavigate}
          range={{ start, end, filters: [] }}
        />
      ) : read.isError ? (
        <Stack direction="row" alignItems="center" gap={1}>
          <Typography variant="s1" color="text.secondary" sx={{ flex: 1 }}>
            The map could not be drawn.
          </Typography>
          <Button size="small" color="inherit" onClick={() => read.refetch()}>
            Retry
          </Button>
        </Stack>
      ) : (
        <Skeleton
          variant="rounded"
          height={420}
          aria-label="Map appears when the map data loads"
        />
      )}
      <Stack direction="row" alignItems="center" gap={1} sx={{ mt: 1 }}>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          {drawable && (
            <Typography variant="s3" color="text.secondary">
              {note}
            </Typography>
          )}
        </Box>
        <Button
          size="small"
          color="inherit"
          endIcon={<Iconify icon="solar:arrow-right-linear" width={14} />}
          onClick={onOpenFull}
        >
          Open as full view
        </Button>
      </Stack>
    </Box>
  );
}

MapCard.propTypes = {
  projectId: PropTypes.string.isRequired,
  // The page's grouping: the card draws it when the map can (What users
  // want otherwise).
  lens: PropTypes.string,
  lensName: PropTypes.string,
  // Where the map's 14 days end (the page's window).
  end: PropTypes.string.isRequired,
  canWrite: PropTypes.bool,
  // View › Map.
  onOpenFull: PropTypes.func.isRequired,
  onOpenTopic: PropTypes.func.isRequired,
  onNavigate: PropTypes.func,
};

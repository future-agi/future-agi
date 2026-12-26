import React, { useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import { Box, Typography } from "@mui/material";
import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import Iconify from "src/components/iconify";
import { useGetTraceDetail } from "src/api/project/trace-detail";
import CellMarkdown from "src/sections/common/CellMarkdown";
import { dsRadius } from "src/theme/ds-tokens";
import { endpoints, readQuery } from "src/utils/axios";
import { buildConversation } from "../TracesDrawer/sessionModel";
import { ShowMore, text12 } from "./ScorePart";
import { plural } from "./scoreText";

// A scored trace or span as one reads it to judge it: what was asked, what was
// answered, and the turns before. The tree, the graph and the attributes are
// one tab further.

const PAGE = 50;
/** Exchanges shown before the scored one; earlier ones are a press away. */
const SHOWN_BEFORE = 2;

const ROLES = {
  user: ["User", "solar:user-linear"],
  agent: ["Agent", "solar:cpu-bolt-linear"],
};

/** The first traces of a session, oldest first. */
function useSessionTraces(sessionId) {
  return useQuery({
    queryKey: ["score-conversation", sessionId],
    queryFn: () =>
      readQuery(endpoints.project.traceSessionQuery(sessionId), {
        params: { page_number: 0, page_size: PAGE },
      }),
    select: (res) => res?.data?.result?.response ?? [],
    enabled: Boolean(sessionId),
    staleTime: 60_000,
    // The exchange itself is there without the others.
    meta: { errorHandled: true },
  });
}

const bare = (id) =>
  String(id ?? "")
    .replace(/-/g, "")
    .toLowerCase();
const isSameId = (a, b) => bare(a) === bare(b);

const findSpan = (entries, id) => {
  for (const { observation_span: span, children } of entries ?? []) {
    if (span?.id === id) return span;
    const found = findSpan(children, id);
    if (found) return found;
  }
  return null;
};

function Turn({ role, text }) {
  const [name, icon] = ROLES[role];
  return (
    <Box data-testid="score-turn" data-role={role}>
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 0.5,
          mb: 0.25,
          color: "text.secondary",
        }}
      >
        <Iconify icon={icon} width={13} />
        <Typography sx={{ ...text12, fontWeight: 600 }}>{name}</Typography>
      </Box>
      <Box sx={{ overflowWrap: "anywhere", lineHeight: "20px" }}>
        <CellMarkdown spacing={6} fontSize={13} text={text} />
      </Box>
    </Box>
  );
}
Turn.propTypes = {
  role: PropTypes.oneOf(["user", "agent"]).isRequired,
  text: PropTypes.string.isRequired,
};

const Turns = ({ turns }) =>
  turns.map((turn) => (
    <Turn key={turn.key} role={turn.role} text={turn.text} />
  ));

/** The traces before or after the scored one, each a question and an answer. */
const exchanges = (rows) =>
  rows
    .map((row) => buildConversation([row]))
    .filter((turns) => turns.length > 0);

const STACK = { display: "flex", flexDirection: "column", gap: 2 };

/** Reads the conversation one goes to next while this one is on the page. */
function ReadAhead({ traceId, projectId }) {
  const { data } = useGetTraceDetail(traceId, { projectId });
  useSessionTraces(data?.trace?.session);
  return null;
}
ReadAhead.propTypes = {
  traceId: PropTypes.string.isRequired,
  projectId: PropTypes.string,
};

/** From when on what was scored stands alone until the rest is read. */
const LONG_MS = 800;

/** `item` is what was scored; `trace` and `entries` are the opened trace and
 * its spans, as the trace drawer has read them. `aheadId` is the trace that
 * comes next. */
export default function ReadItem({
  item,
  trace,
  entries,
  isLoading,
  projectId,
  aheadId,
}) {
  const [isAllBefore, setIsAllBefore] = useState(false);
  const [isAfter, setIsAfter] = useState(false);
  const [isLong, setIsLong] = useState(false);
  const session = useSessionTraces(trace?.session);
  const isReadingOn = Boolean(trace?.session) && session.isLoading;
  useEffect(() => {
    if (!isReadingOn) return undefined;
    const timer = setTimeout(() => setIsLong(true), LONG_MS);
    return () => clearTimeout(timer);
  }, [isReadingOn]);
  const span =
    item.source_type === "observation_span"
      ? findSpan(entries, item.span_id)
      : null;
  const said = useMemo(() => {
    const { input, output } = span ?? trace ?? {};
    return buildConversation([{ trace_id: item.trace_id, input, output }]);
  }, [span, trace, item.trace_id]);
  const { before, after, isBeyond, isCut } = useMemo(() => {
    const rows = session.data ?? [];
    const at = rows.findIndex((row) => isSameId(row.trace_id, item.trace_id));
    // A full page: the session goes on after what is read of it.
    const isFull = rows.length >= PAGE;
    return at < 0
      ? { before: [], after: [], isBeyond: isFull }
      : {
          before: exchanges(rows.slice(0, at)),
          after: exchanges(rows.slice(at + 1)),
          isCut: isFull,
        };
  }, [session.data, item.trace_id]);

  // While the next trace is read the drawer may still hold the last one.
  const isOther = Boolean(trace) && !isSameId(trace.id, item.trace_id);
  if (isLoading || isOther || (isReadingOn && !isLong))
    return (
      <Box sx={{ p: 2, flex: 1 }}>
        <ContentSkeleton variant="panel" label="Loading the conversation" />
      </Box>
    );
  if (!said.length)
    return (
      <Box sx={{ flex: 1 }}>
        <EmptyState
          title="No text to read here"
          description="This trace has neither a question nor an answer in words. Trace shows what it holds."
        />
      </Box>
    );
  const shown = isAllBefore ? before : before.slice(-SHOWN_BEFORE);
  const hidden = before.length - shown.length;
  return (
    <Box
      // The page's own keys scroll it, once it is reached with Tab.
      tabIndex={0}
      role="region"
      aria-label="Conversation"
      sx={{ flex: 1, minHeight: 0, overflow: "auto", px: 2, py: 2 }}
    >
      {aheadId && !isSameId(aheadId, item.trace_id) && (
        <ReadAhead traceId={aheadId} projectId={projectId} />
      )}
      <Box sx={{ ...STACK, maxWidth: "76ch" }}>
        {isReadingOn && (
          <Typography role="status" sx={{ ...text12, color: "text.secondary" }}>
            Reading what came before
          </Typography>
        )}
        {isBeyond && (
          <Typography sx={{ ...text12, color: "text.secondary" }}>
            {`What came before is not shown here: this is not among the first ${PAGE} traces of its session.`}
          </Typography>
        )}
        {hidden > 0 && (
          <Box>
            <ShowMore onClick={() => setIsAllBefore(true)}>
              {`Show ${plural(hidden, "earlier exchange")}`}
            </ShowMore>
          </Box>
        )}
        {shown.map((turns) => (
          <Box key={turns[0].key} sx={{ ...STACK, px: 1.5 }}>
            <Turns turns={turns} />
          </Box>
        ))}
        <Box
          component="section"
          aria-label="What was scored"
          data-testid="score-scored"
          sx={{
            ...STACK,
            p: 1.5,
            border: "1px solid",
            borderColor: "text.disabled",
            borderRadius: `${dsRadius.md}px`,
          }}
        >
          <Turns turns={said} />
        </Box>
        {isAfter &&
          after.map((turns) => (
            <Box key={turns[0].key} sx={{ ...STACK, px: 1.5 }}>
              <Turns turns={turns} />
            </Box>
          ))}
        {after.length > 0 && (
          <Box>
            <ShowMore open={isAfter} onClick={() => setIsAfter((on) => !on)}>
              {isAfter
                ? "Hide what came after"
                : isCut
                  ? `Show the next ${plural(after.length, "exchange")}`
                  : `Show what came after, ${plural(after.length, "exchange")}`}
            </ShowMore>
          </Box>
        )}
      </Box>
    </Box>
  );
}
ReadItem.propTypes = {
  item: PropTypes.object.isRequired,
  trace: PropTypes.object,
  entries: PropTypes.array,
  isLoading: PropTypes.bool,
  projectId: PropTypes.string,
  aheadId: PropTypes.string,
};

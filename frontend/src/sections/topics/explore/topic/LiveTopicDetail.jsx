import { paths } from "src/routes/paths";
import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Link as RouterLink,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  Drawer,
  Link,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import ErrorState from "src/components/error-state";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { CAPABILITY, useFeatureDenied } from "src/hooks/useCapabilities";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import {
  askLink,
  insightsReportLink,
} from "src/sections/projects/observeHandoff";
import TopicWhyButton from "../../why/TopicWhyButton";
import { useTopicsConfig } from "../api/configApi";
import { useTopicDetail, fetchTopicUnits } from "../api/topicApi";
import { useTopicSessions, useTranscript } from "../api/topicSessionsApi";
import { liveTopicPath, reportWindow } from "../live/liveModel";
import { useLiveCohort } from "../live/liveCohort";
import { metric, shortDay } from "../exploreModel";
import { panel, titleStyle } from "../TopicAttention";
import TopicTimeline from "../TopicTimeline";
import { DetailChart } from "../TopicDetailSummary";
import OutcomeBar from "../OutcomeBars";
import TopicFixPlan from "./TopicFixPlan";
import { CLOSE_LOOP_ID } from "./CloseLoop";

const row = {
  direction: "row",
  alignItems: "center",
  gap: 1,
  flexWrap: "wrap",
};
const section = { ...panel, p: 2 };
const subtitle = { typography: "s1", color: "text.secondary" };

function Transcript({ projectId, lens, id, close }) {
  const query = useTranscript(projectId, id, lens);
  return (
    <Drawer
      anchor="right"
      open
      onClose={close}
      PaperProps={{
        role: "dialog",
        "aria-label": "Conversation",
        sx: { width: "min(100vw,460px)", p: 2.5 },
      }}
    >
      <Stack {...row} justifyContent="space-between" sx={{ mb: 2 }}>
        <Typography component="h2" variant="m2">
          Conversation
        </Typography>
        <Button color="inherit" size="small" onClick={close}>
          Close
        </Button>
      </Stack>
      {query.isError ? (
        <ErrorState title="Conversation unavailable" onRetry={query.refetch} />
      ) : query.isLoading ? (
        <Skeleton height={160} />
      ) : (
        <Stack gap={1.5}>
          {query.data?.turns?.length ? (
            query.data.turns.map((turn) => (
              <Box
                key={turn.index}
                sx={{
                  p: 1.5,
                  borderRadius: 1,
                  bgcolor: turn.broke ? "status.warning.bg" : "action.hover",
                }}
              >
                <Typography variant="s1" fontWeight={600}>
                  {turn.tool?.name || turn.role}
                  {turn.broke && " · First issue"}
                </Typography>
                <Typography
                  component="div"
                  variant="m3"
                  sx={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}
                >
                  {turn.text}
                </Typography>
              </Box>
            ))
          ) : (
            <Typography variant="s1">
              {query.data?.summary || "No retained transcript"}
            </Typography>
          )}
        </Stack>
      )}
    </Drawer>
  );
}
Transcript.propTypes = {
  projectId: PropTypes.string.isRequired,
  lens: PropTypes.string.isRequired,
  id: PropTypes.string.isRequired,
  close: PropTypes.func.isRequired,
};

function Evidence({ projectId, topicId, range, open, unit }) {
  const [cursors, setCursors] = useState([]);
  const [failed, setFailed] = useState(false);
  const query = useTopicSessions(projectId, topicId, {
    ...range,
    kind: failed ? "ended_badly" : "all",
    cursor: cursors.at(-1),
    page_size: 12,
  });
  const result = query.data;
  return (
    <Stack spacing={1} sx={section}>
      <Stack {...row}>
        <Typography component="h3" sx={{ ...titleStyle, flex: 1 }}>
          Conversations
        </Typography>
        <Button
          size="small"
          color="inherit"
          aria-pressed={failed}
          onClick={() => {
            setFailed(!failed);
            setCursors([]);
          }}
        >
          {failed ? "Show all" : "Ended badly"}
        </Button>
      </Stack>
      {query.isError ? (
        <ErrorState
          title="Could not load conversations"
          onRetry={query.refetch}
        />
      ) : query.isLoading ? (
        <Skeleton height={120} />
      ) : (
        <>
          {result?.rows?.map((item) => (
            <ButtonBase
              key={item.unit_id}
              onClick={() => open(item.unit_id)}
              sx={{
                py: 1,
                gap: 1,
                textAlign: "left",
                justifyContent: "space-between",
                borderTop: "1px solid",
                borderColor: "divider",
                "&:hover,&.Mui-focusVisible": { bgcolor: "action.hover" },
              }}
            >
              <Typography
                component="span"
                variant="s1"
                noWrap
                title={item.ask || item.summary}
                sx={{ minWidth: 0, flex: 1 }}
              >
                {item.ask || item.summary || item.unit_id}
              </Typography>
              <Typography component="span" variant="s1" color="text.secondary">
                {item.outcome}
              </Typography>
              <Box component="span" sx={subtitle}>
                {shortDay(item.started_at)}
              </Box>
            </ButtonBase>
          ))}
          {!result?.rows?.length && (
            <Typography variant="s1" color="text.secondary">
              No matching conversations
            </Typography>
          )}
          <Stack {...row} justifyContent="flex-end">
            <Box sx={{ ...subtitle, mr: "auto" }}>
              {formatCount(result?.total)} {unit}
            </Box>
            <Button
              size="small"
              disabled={!cursors.length}
              onClick={() => setCursors(cursors.slice(0, -1))}
            >
              Previous
            </Button>
            <Button
              size="small"
              disabled={!result?.next_cursor}
              onClick={() => setCursors([...cursors, result.next_cursor])}
            >
              Next
            </Button>
          </Stack>
        </>
      )}
    </Stack>
  );
}
Evidence.propTypes = {
  projectId: PropTypes.string.isRequired,
  topicId: PropTypes.string.isRequired,
  range: PropTypes.object.isRequired,
  open: PropTypes.func.isRequired,
  unit: PropTypes.string,
};

export default function LiveTopicDetail() {
  const { observeId: projectId, lens } = useParams();
  const [params] = useSearchParams();
  const cohort = params.get("cohort");
  const { missing, filters } = useLiveCohort(projectId, cohort);
  if (missing)
    return (
      <Alert severity="warning" sx={{ m: 3 }}>
        This selection is unavailable.{" "}
        <Link
          component={RouterLink}
          to={
            paths.dashboard.insightsHub.overview(projectId) +
            "?" +
            new URLSearchParams({ lens })
          }
        >
          Reapply filters in Topics
        </Link>
      </Alert>
    );
  return (
    <ScopedTopic key={cohort ?? "all"} cohort={cohort} filters={filters} />
  );
}

function ScopedTopic({ cohort, filters }) {
  const { observeId: projectId, topicId, lens } = useParams();
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const [initial] = useState(() => reportWindow("14", Date.now()));
  const range = {
    start: params.get("start") || initial.start,
    end: params.get("end") || initial.end,
    ...(cohort ? { cohort, filters } : {}),
  };
  const config = useTopicsConfig(projectId);
  const basic =
    config.data?.reading_mode === "basic" ||
    (!config.data && params.get("basic") === "1");
  const measure =
    params.get("measure") ||
    (basic
      ? "error_share"
      : lens === "short"
        ? "ended_badly"
        : "resolution_rate");
  const compare = params.get("compare") || "prev7";
  const query = useTopicDetail(projectId, topicId, {
    ...range,
    measure,
    compare,
  });
  const data = query.data;
  const topic = data?.topic;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const canRun = useCanStartRuns();
  const denied = useFeatureDenied(CAPABILITY.INSTANT_EVAL);
  const active = useRef(null);
  useEffect(() => () => active.current?.abort(), []);
  const backParams = new URLSearchParams({ lens, measure, compare });
  if (cohort) backParams.set("cohort", cohort);
  const days = (Date.parse(range.end) - Date.parse(range.start)) / 86400000;
  if ([1, 7, 14, 30].includes(days)) backParams.set("days", String(days));
  const back =
    paths.dashboard.insightsHub.overview(projectId) + "?" + backParams;
  if (query.isLoading)
    return <Skeleton variant="rounded" sx={{ m: 3 }} height={360} />;
  if (query.isError || !topic || topic.id !== topicId || topic.lens !== lens)
    return (
      <Stack sx={{ m: 3 }} gap={2}>
        <Link component={RouterLink} to={back}>
          Back to Topics
        </Link>
        <ErrorState title="This topic is unavailable" onRetry={query.refetch} />
      </Stack>
    );
  const scope = {
    project_id: projectId,
    lens,
    measure,
    compare,
    basic,
    ...range,
  };
  const path = (id) => liveTopicPath(scope, { id, lens });
  if (topic.merged_into)
    return (
      <Alert severity="info" sx={{ m: 3 }}>
        This topic moved to{" "}
        <Link component={RouterLink} to={path(topic.merged_into.id)}>
          {topic.merged_into.name}
        </Link>
      </Alert>
    );
  const goal = params.has("goal") ? Number(params.get("goal")) : null;
  const value =
    data.metrics?.find((m) => m.id === "measure") ??
    data.metrics?.find((m) => m.id === measure);
  const unit = value?.unit ?? "pct";
  const example = params.get("example");
  const open = (id) => {
    const next = new URLSearchParams(params);
    if (id) next.set("example", id);
    else next.delete("example");
    setParams(next, { replace: true });
  };
  const handoff = async (ask) => {
    if (busy) return;
    setBusy(true);
    setError(null);
    const controller = new AbortController();
    active.current = controller;
    try {
      const selected = await fetchTopicUnits(
        projectId,
        topicId,
        { ...range, limit: 1000 },
        controller.signal,
      );
      if (controller.signal.aborted) return;
      if (!selected.unit_ids?.length) {
        setError("No retained sessions to open.");
        return;
      }
      const population = selected.unit_ids.map((id) => ({
        id,
        time: "",
        user_id: "",
      }));
      const base = {
        unit: data.unit,
        population,
        label: `${topic.name} · ${selected.truncated ? "newest " : ""}${formatCount(population.length)} ${data.unit_label.many}`,
        source: "Topics",
        back: {
          label: "Back to topic",
          href: path(topic.id),
          from: `From topic: ${topic.name}`,
        },
      };
      navigate(
        ask
          ? askLink(
              projectId,
              {
                ...base,
                questions: [
                  {
                    answerType: "yes_no",
                    question: `Was the request for “${topic.name}” resolved?`,
                  },
                ],
              },
              { target: "hub" },
            )
          : insightsReportLink(
              projectId,
              {
                ...base,
                question: `What prevents resolution for “${topic.name}”?`,
              },
              { target: "hub" },
            ),
      );
    } catch {
      if (!controller.signal.aborted)
        setError("Could not load the selected sessions.");
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  };
  const entries = (data.series ?? []).map((d) => ({
    date: d.date,
    value: d.measure,
    sessions: d.sessions,
  }));
  const dailyResolution =
    !basic && measure === "resolution_rate" && unit === "pct"
      ? entries
          .filter((entry) => Number.isFinite(Date.parse(entry.date)))
          .map((entry) => ({
            day: entry.date,
            sessions: entry.sessions,
            resolution:
              entry.sessions > 0 &&
              Number.isFinite(entry.value) &&
              entry.value >= 0 &&
              entry.value <= 1
                ? entry.value
                : null,
          }))
      : [];
  const series = [
    {
      ...topic,
      daily: entries,
      sparkline: entries.map((d) => ({ date: d.date, value: d.sessions })),
    },
  ];
  return (
    <Stack spacing={2} sx={{ px: { xs: 1.5, sm: 3 }, py: 2 }}>
      <Stack {...row}>
        <Link
          component={RouterLink}
          to={back}
          color="text.secondary"
          variant="s1"
        >
          Topics
        </Link>
        <Box sx={subtitle}>/ {data.lens.name}</Box>
        <Box sx={{ ...subtitle, ml: "auto" }}>
          {shortDay(range.start)} – {shortDay(range.end)} · Live
          {cohort &&
            ` · ${filters.length} active filter${filters.length === 1 ? "" : "s"}`}
        </Box>
      </Stack>
      <Stack {...row}>
        <Typography
          component="h2"
          variant="m2"
          sx={{ fontWeight: 600, flex: "1 1 200px", overflowWrap: "anywhere" }}
        >
          {topic.name}
        </Typography>
        {topic.sessions > 0 && (
          <TopicWhyButton
            projectId={projectId}
            topicId={topicId}
            lens={lens}
            measure={measure}
            name={topic.name}
            {...range}
          />
        )}
        {canRun && topic.sessions > 0 && (
          <>
            <Button
              size="small"
              color="inherit"
              variant="outlined"
              onClick={() => handoff(false)}
              disabled={busy}
            >
              New report
            </Button>
            <Button
              size="small"
              variant="contained"
              onClick={() =>
                document
                  .getElementById(CLOSE_LOOP_ID)
                  ?.scrollIntoView({ behavior: "smooth" })
              }
            >
              Fix plan
            </Button>
          </>
        )}
      </Stack>
      {error && (
        <Alert severity="error" onClose={() => setError(null)}>
          {error}
        </Alert>
      )}
      {!topic.sessions ? (
        <Alert severity="info">No sorted sessions in this time range.</Alert>
      ) : (
        <>
          <Box
            component="dl"
            aria-label="Topic metrics"
            sx={{
              ...panel,
              display: "grid",
              gridTemplateColumns:
                "repeat(auto-fit,minmax(min(100%,150px),1fr))",
              m: 0,
              bgcolor: "divider",
              gap: "1px",
            }}
          >
            {(data.metrics ?? []).map((cell) => (
              <Box key={cell.id} sx={{ p: 1.75, bgcolor: "background.paper" }}>
                <Box component="dt" sx={subtitle}>
                  {cell.label}
                </Box>
                <Box
                  component="dd"
                  sx={{ m: 0, mt: 0.5, fontSize: 20, fontWeight: 600 }}
                >
                  {metric(cell.value, cell.unit)}
                </Box>
                {Number.isFinite(cell.previous) && (
                  <Box sx={subtitle}>
                    Previous · {metric(cell.previous, cell.unit)}
                  </Box>
                )}
              </Box>
            ))}
          </Box>
          {dailyResolution.length > 1 ? (
            <DetailChart series={dailyResolution} />
          ) : (
            entries.length > 1 && (
              <Box sx={panel}>
                <Typography component="h3" sx={{ ...titleStyle, px: 2, pt: 2 }}>
                  {value?.label || measure.replaceAll("_", " ")} ·{" "}
                  {Math.min(14, entries.length)}-day trend
                </Typography>
                <TopicTimeline
                  topics={series}
                  measure={{ label: value?.label || measure, unit }}
                />
              </Box>
            )
          )}
          <TopicFixPlan
            projectId={projectId}
            topic={topic}
            lens={lens}
            unit={data.unit}
            window={range}
            basic={basic}
            key={basic ? "errors" : "resolution"}
            goal={
              measure === "resolution_rate" && goal > 0 && goal <= 1
                ? goal
                : null
            }
            alert={data.alert}
            askDenied={denied}
            onEval={() => handoff(true)}
          />
          {!cohort && topic.root_cause?.text && (
            <Box sx={section}>
              <Typography component="h3" sx={titleStyle}>
                Reported cause
              </Typography>
              <Typography variant="s1">{topic.root_cause.text}</Typography>
            </Box>
          )}
          {data.subtopics?.length > 0 && (
            <Stack gap={1} sx={section}>
              <Typography component="h3" sx={titleStyle}>
                Subtopics
              </Typography>
              {data.subtopics.map((sub) => (
                <Box
                  key={sub.id}
                  component={RouterLink}
                  to={path(sub.id)}
                  sx={{
                    display: "grid",
                    alignItems: "center",
                    gridTemplateColumns:
                      "minmax(0,1fr) auto minmax(55px,1fr) auto",
                    gap: 1,
                    textDecoration: "none",
                    color: "text.primary",
                    py: 0.5,
                    "&:hover": { bgcolor: "action.hover" },
                  }}
                >
                  <Typography variant="s1" title={sub.name} noWrap>
                    {sub.name}
                  </Typography>
                  <Box sx={subtitle}>{formatCount(sub.sessions)}</Box>
                  <OutcomeBar topic={sub} max={topic.sessions} />
                  <Box sx={subtitle}>{metric(sub.measure?.value, unit)}</Box>
                </Box>
              ))}
            </Stack>
          )}
          {data.concentration?.length > 0 && (
            <Box
              sx={{
                display: "grid",
                gridTemplateColumns:
                  "repeat(auto-fit,minmax(min(100%,260px),1fr))",
                gap: 1.5,
              }}
            >
              {data.concentration.map((group) => (
                <Stack key={group.property.key} sx={section} gap={1}>
                  <Typography component="h3" sx={titleStyle}>
                    {group.property.label}
                  </Typography>
                  {group.values.slice(0, 5).map((item, i) => (
                    <Stack key={i} {...row}>
                      <Typography
                        variant="s1"
                        noWrap
                        title={item.label}
                        sx={{ flex: 1 }}
                      >
                        {item.label}
                      </Typography>
                      <Box sx={subtitle}>{formatCount(item.sessions)}</Box>
                      <Typography
                        variant="s1"
                        color={item.worse ? "error.main" : "text.primary"}
                      >
                        {metric(
                          item.value,
                          group.kind === "incidence" ? "pct" : unit,
                        )}
                      </Typography>
                    </Stack>
                  ))}
                  {group.note && <Box sx={subtitle}>{group.note}</Box>}
                </Stack>
              ))}
            </Box>
          )}
          <Evidence
            projectId={projectId}
            topicId={topicId}
            range={range}
            open={open}
            unit={data.unit_label.many}
          />
        </>
      )}
      {example && (
        <Transcript
          projectId={projectId}
          lens={lens}
          id={example}
          close={() => open(null)}
        />
      )}
    </Stack>
  );
}

ScopedTopic.propTypes = {
  cohort: PropTypes.string,
  filters: PropTypes.array.isRequired,
};

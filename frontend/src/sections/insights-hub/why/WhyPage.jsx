import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import {
  Link as RouterLink,
  Navigate,
  useParams,
  useSearchParams,
} from "react-router-dom";
import {
  Box,
  Button,
  Chip,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import ContentSkeleton from "src/components/content-skeleton";
import Iconify from "src/components/iconify";
import Section from "src/components/section";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { paths } from "src/routes/paths";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { errorStatus } from "src/sections/projects/requestErrors";
import { HUB_TABS, hubPath } from "../insightsHubLinks";
import AskAboutChange from "./AskAboutChange";
import CauseRows from "./CauseRows";
import ChipPopover from "./ChipPopover";
import Hero from "./Hero";
import RuledOut from "./RuledOut";
import Waterfall from "./Waterfall";
import WhereItDropped from "./WhereItDropped";
import { useWhyExplainerFlag } from "./whyExplainerFlag";
import {
  OPEN_STATUSES,
  causeRows,
  changeIsWorse,
  changeOf,
  formatAmount,
  formatValue,
  isFinalError,
  metricLabel,
  questionOf,
  ruledOutRows,
  shownConfidence,
  snapshotNotes,
  stripSources,
  unitOf,
  useWhyExplanation,
  waterfallModel,
  whereModel,
  windowLabel,
} from "./whyApi";

// /dashboard/insights/:observeId/reports/why/:explanationId: one saved
// change explanation, a page of the hub's Reports tab (which stays
// underlined). The hub page above it has already checked the project and
// holds the page's title, so the question here is a section heading.
// Under the answer: what caused how much, where it dropped, and the row to
// ask about the change.
//
// ?state=loading|error|empty previews those states; any other value is
// ignored.

const PREVIEWS = ["loading", "error", "empty"];

const GONE = "This explanation doesn't exist or you don't have access";
const NOT_LICENSED = "Insights is not in your organization's plan or license";

function Frame({ observeId, title, badge, children }) {
  return (
    <Box sx={{ px: 2, pb: 3, maxWidth: 1152 }}>
      <Stack
        direction="row"
        alignItems="center"
        gap={1}
        sx={{ mb: 1.5, minWidth: 0 }}
      >
        <Tooltip title="Back to Reports">
          <IconButton
            component={RouterLink}
            to={hubPath(observeId, HUB_TABS.REPORTS)}
            size="small"
            aria-label="Back to Reports"
          >
            <Iconify icon="solar:arrow-left-linear" />
          </IconButton>
        </Tooltip>
        <Typography variant="m1" component="h2" noWrap sx={{ minWidth: 0 }}>
          {title}
        </Typography>
        {badge}
      </Stack>
      {children}
    </Box>
  );
}

Frame.propTypes = {
  observeId: PropTypes.string,
  title: PropTypes.node.isRequired,
  badge: PropTypes.node,
  children: PropTypes.node,
};

function Loading({ label }) {
  return <ContentSkeleton variant="page" label={label} />;
}

Loading.propTypes = { label: PropTypes.string.isRequired };

function NothingToExplain() {
  return (
    <EmptyState
      icon="solar:chart-2-linear"
      title="Nothing to explain"
      description="This explanation saved no numbers."
    />
  );
}

// Only an administrator can lift a licence refusal, in the License settings.
// A hosted organization has no such page (the message names the plan), so
// the page offers it only on a self-hosted install.
function LicenseSettings() {
  return (
    <Button
      component={RouterLink}
      to={paths.dashboard.settings.eeLicenses}
      variant="outlined"
      color="inherit"
      size="small"
    >
      License settings
    </Button>
  );
}

// Measure, scope and window, read-only on a saved explanation; then, as
// small text on the right, when its numbers are from and whether the
// change has recovered since.
function ScopeRow({ explanation }) {
  const items = [
    { key: "measure", tip: "Measure", text: metricLabel(explanation) },
    { key: "scope", tip: "Scope", text: "Whole project" },
    { key: "window", tip: "Window", text: windowLabel(explanation?.request) },
  ].filter((item) => item.text);
  const notes = snapshotNotes(explanation);
  return (
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      gap={1}
      sx={{ mb: 2 }}
    >
      {items.map((item) => (
        <Tooltip key={item.key} title={item.tip}>
          <Chip
            size="small"
            variant="outlined"
            label={item.text}
            data-testid={`why-scope-${item.key}`}
          />
        </Tooltip>
      ))}
      {notes.length > 0 && (
        <Stack direction="row" gap={1.5} sx={{ ml: "auto" }}>
          {notes.map((note) => (
            <Tooltip key={note.key} title={note.tip}>
              <Typography
                variant="s3"
                tabIndex={0}
                data-testid={`why-scope-${note.key}`}
                sx={{ color: "text.tertiary" }}
              >
                {note.text}
              </Typography>
            </Tooltip>
          ))}
        </Stack>
      )}
    </Stack>
  );
}

ScopeRow.propTypes = { explanation: PropTypes.object };

// The change once, as numbers: "61% ↓31 points". Colour on the change only.
function DeltaBadge({ result, worse }) {
  const change = changeOf(result);
  if (!change) return null;
  const unit = unitOf(result);
  const color =
    worse === true
      ? "status.danger.fg"
      : worse === false
        ? "status.success.fg"
        : "text.tertiary";
  return (
    <Stack
      direction="row"
      alignItems="baseline"
      gap={0.75}
      data-testid="why-delta"
    >
      <Typography variant="s1" sx={{ fontVariantNumeric: "tabular-nums" }}>
        {formatValue(change.after, unit)}
      </Typography>
      <Typography variant="s1" sx={{ fontWeight: 500, color }}>
        {`${change.delta < 0 ? "↓" : "↑"}${formatAmount(change.delta, unit)}`}
      </Typography>
    </Stack>
  );
}

DeltaBadge.propTypes = {
  result: PropTypes.object,
  worse: PropTypes.bool,
};

// What caused how much: the waterfall, a row per measured part, then the
// changes checked and ruled out. Nothing shows when the run measured no
// part and ruled nothing out.
function CausedSection({ result, sources, worse, onOpenLead }) {
  const model = useMemo(() => waterfallModel(result), [result]);
  const rows = causeRows(result, model);
  const ruled = ruledOutRows(result, sources);
  if (!model && !ruled.length) return null;
  return (
    <Section
      component="section"
      aria-label="What caused how much"
      title="What caused how much"
      sx={{ mt: 3 }}
    >
      {model && (
        <Waterfall model={model} worse={worse} onOpenLead={onOpenLead} />
      )}
      <CauseRows
        rows={rows}
        unit={model?.unit}
        digits={model?.partDecimals}
        delta={model?.delta}
        worse={worse}
      />
      <RuledOut rows={ruled} unit={unitOf(result)} />
    </Section>
  );
}

CausedSection.propTypes = {
  result: PropTypes.object,
  sources: PropTypes.array.isRequired,
  worse: PropTypes.bool,
  onOpenLead: PropTypes.func,
};

const hasContent = (result) =>
  Boolean(
    result &&
      ((Array.isArray(result.series?.points) &&
        result.series.points.length > 0) ||
        (Array.isArray(result.sources) && result.sources.length > 0) ||
        result.verdict?.headline),
  );

// The explanation's own project, when it names one.
const projectOf = (explanation) => {
  const id = explanation?.project_id;
  return id === undefined || id === null || id === "" ? null : String(id);
};

export default function WhyPage() {
  const { observeId, explanationId } = useParams();
  const [searchParams] = useSearchParams();
  const requested = searchParams.get("state");
  const preview = PREVIEWS.includes(requested) ? requested : null;
  const flag = useWhyExplainerFlag();
  const { isCloud } = useDeploymentMode();
  const licenseAction = isCloud ? undefined : <LicenseSettings />;
  const query = useWhyExplanation(explanationId, {
    enabled: flag.enabled && !preview,
  });
  const explanation = query.data ?? null;
  const result = explanation?.result ?? null;
  const sources = useMemo(() => stripSources(result), [result]);
  const worse = changeIsWorse(explanation?.request, changeOf(result)?.delta);
  const [chip, setChip] = useState(null);
  const completed = explanation?.status === "completed" && hasContent(result);
  // A link that names another project than the explanation's: the page
  // moves to the explanation's own project rather than show it under this
  // one's picker.
  const ownProject = projectOf(explanation);
  const elsewhere = Boolean(
    ownProject &&
      observeId &&
      ownProject.toLowerCase() !== String(observeId).toLowerCase(),
  );
  const projectId = ownProject ?? observeId ?? null;

  // One view per explanation, once its answer shows. Ids and fixed words
  // only: no question, headline, label or lane text leaves the page.
  const viewedRef = useRef(null);
  useEffect(() => {
    if (!completed || preview || elsewhere) return;
    if (viewedRef.current === explanationId) return;
    viewedRef.current = explanationId;
    trackEvent(Events.whyExplainerViewed, {
      project_id: projectId,
      explanation_id: explanationId ?? null,
      verdict_kind: result?.verdict?.kind ?? null,
      family: result?.family ?? null,
      confidence: shownConfidence(result, sources),
    });
  }, [
    completed,
    preview,
    elsewhere,
    explanationId,
    projectId,
    result,
    sources,
  ]);

  const openChip = useCallback(
    (source, anchorEl) => {
      setChip({ source, anchorEl });
      trackEvent(Events.whyChipOpened, {
        project_id: projectId,
        explanation_id: explanationId ?? null,
        source: source.lane,
        state: source.state,
      });
    },
    [projectId, explanationId],
  );
  // An open lead under the waterfall opens that lane's chip popover.
  const openLead = useCallback(
    (lane, anchorEl) => {
      const source = sources.find((item) => item.lane === lane);
      if (source) openChip(source, anchorEl);
    },
    [sources, openChip],
  );

  if (!flag.ready) return <Loading label="Loading" />;
  // The flag turned out off while the route was still registered.
  if (!flag.enabled) return <Navigate to="/404" replace />;

  const frame = (content, badge = null) => (
    <Frame observeId={observeId} title={questionOf(explanation)} badge={badge}>
      {content}
    </Frame>
  );
  const retry = () => query.refetch();

  if (preview === "loading") {
    return frame(<Loading label="Loading the explanation" />);
  }
  if (preview === "error") {
    return frame(
      <ErrorState title="Could not load this explanation" onRetry={retry} />,
    );
  }
  if (preview === "empty") return frame(<NothingToExplain />);

  // A failed read, also one while the run was still working: polling stops
  // on an error, so the page offers a retry instead of a loader that waits.
  const stillWorking = OPEN_STATUSES.includes(explanation?.status);
  if (query.isError && (!explanation || stillWorking)) {
    const status = errorStatus(query.error);
    if (status === 402) {
      return frame(<ErrorState title={NOT_LICENSED} action={licenseAction} />);
    }
    const gone = status === 404 || status === 403;
    return frame(
      <ErrorState
        title={gone ? GONE : "Could not load this explanation"}
        onRetry={isFinalError(status) ? undefined : retry}
      />,
    );
  }
  if (!explanation) {
    // A read that answered with nothing has nothing to wait for.
    return frame(
      query.isPending ? (
        <Loading label="Loading the explanation" />
      ) : (
        <NothingToExplain />
      ),
    );
  }
  if (elsewhere) {
    return (
      <Navigate
        to={paths.dashboard.insightsHub.why(ownProject, explanationId)}
        replace
      />
    );
  }
  if (stillWorking) {
    const { step, steps } = explanation.progress ?? {};
    return frame(
      <Loading
        label={
          step && steps
            ? `Working out why it changed, step ${step} of ${steps}`
            : "Working out why it changed"
        }
      />,
    );
  }
  if (explanation.status === "failed") {
    // "license": only an administrator can fix it, so no retry.
    const license = explanation.error_code === "license";
    return frame(
      <ErrorState
        title="Could not explain this change"
        detail={explanation.error || undefined}
        action={license ? licenseAction : undefined}
      />,
    );
  }
  if (!completed) return frame(<NothingToExplain />);

  return frame(
    <>
      <ScopeRow explanation={explanation} />
      <Hero
        explanation={explanation}
        sources={sources}
        worse={worse}
        openLane={chip?.source?.lane ?? null}
        onOpenChip={openChip}
      />
      <ChipPopover
        anchorEl={chip?.anchorEl ?? null}
        source={chip?.source ?? null}
        explanation={explanation}
        onClose={() => setChip(null)}
      />
      <CausedSection
        result={result}
        sources={sources}
        worse={worse}
        onOpenLead={openLead}
      />
      <WhereItDropped model={whereModel(result)} worse={worse} />
      <AskAboutChange explanation={explanation} projectId={projectId} />
    </>,
    <DeltaBadge result={result} worse={worse} />,
  );
}

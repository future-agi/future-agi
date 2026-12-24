import React, { forwardRef, useMemo } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { closeSnackbar, enqueueSnackbar } from "notistack";
import {
  Button,
  Chip,
  ListItemIcon,
  ListItemText,
  MenuItem,
  Tooltip,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import { HUB_TABS, hubPath } from "src/sections/insights-hub/insightsHubLinks";
import { useTopicsTabEnabled } from "src/sections/topics/topicsTabFlag";
import {
  useTopicsConfig,
  useTopicsMode,
} from "src/sections/topics/explore/api/configApi";
import { invalidateTopics } from "src/sections/topics/explore/api/topicsKeys";
import {
  trackKeys,
  useTrackTopic,
  useTrackedCategories,
} from "src/sections/topics/explore/api/trackApi";
import {
  VIEWER_CANT_ADD_TOPICS,
  useCanStartRuns,
} from "src/sections/projects/runPermission";
import { ITEM_SX } from "src/sections/topics/explore/track/TrackAsTopicMenuItems";
import {
  TOPIC_LENSES,
  topicLens,
} from "src/sections/topics/explore/topicsFromInsights";

// "Track as a topic" on a report's category: the row ⋯ item that adds the
// category to Topics, its toasts, and the "In Topics" chip of a category
// already tracked. CategoryTracking is the gate a report wraps around its
// rows: outside the Insights hub, with the Topics flag off, or with Topics
// not live, it hands its children null and nothing of this renders.

const ICON = "solar:widget-4-linear";
const MAX_NAME = 255;
const MAX_DESCRIPTION = 2000;
const DEFAULT_LENS = "want";

const lensIdOf = (lens) => (typeof lens === "string" ? lens : lens?.id);

function lensEntry(config, lensId) {
  const lenses = Array.isArray(config?.lenses) ? config.lenses : [];
  return lenses.find((lens) => lensIdOf(lens) === lensId) ?? null;
}

const lensOn = (config, lensId) => {
  const entry = lensEntry(config, lensId);
  if (!entry) return false;
  return typeof entry === "string" || entry.enabled !== false;
};

function lensNameOf(config, lensId) {
  const entry = lensEntry(config, lensId);
  return (
    (typeof entry === "object" && entry?.name) ||
    topicLens(lensId)?.name ||
    lensId
  );
}

/**
 * The Topics lens a report's category goes to: the one its report's lens
 * runs as (usage → want, failures → short, experience → feel) when that
 * lens is on, else "What users want".
 */
// eslint-disable-next-line react-refresh/only-export-components
export function targetLens(reportLens, config) {
  const match = TOPIC_LENSES.find((lens) => lens.insightsLens === reportLens);
  const lensId = match?.id;
  return lensId && lensOn(config, lensId) ? lensId : DEFAULT_LENS;
}

// A toast's button: closes the toast, then opens `href`.
const toastAction = (label, href, navigate) =>
  function ToastAction(key) {
    return (
      <Button
        size="small"
        color="inherit"
        onClick={() => {
          closeSnackbar(key);
          navigate(href);
        }}
      >
        {label}
      </Button>
    );
  };

/** The "In Topics" chip of a category already tracked. Not a button. */
export function InTopicsChip({ item, lensName, unitOne = "session" }) {
  if (!item) return null;
  return (
    <Tooltip
      arrow
      describeChild
      title={
        item.sorting
          ? `Sorting the last 30 days into ${lensName}`
          : `Topics counts this on every new ${unitOne}`
      }
    >
      <Chip
        size="small"
        label="In Topics"
        data-testid="in-topics-chip"
        sx={{
          flexShrink: 0,
          bgcolor: "status.discovery.bg",
          color: "status.discovery.fg",
        }}
      />
    </Tooltip>
  );
}

InTopicsChip.propTypes = {
  item: PropTypes.shape({ sorting: PropTypes.bool }),
  lensName: PropTypes.string,
  unitOne: PropTypes.string,
};

// How long the server's "Topics already counts this" answers are kept.
const MATCHED_KEEP_MS = 30 * 60 * 1000;

/**
 * The report's categories the server said Topics already counts as
 * another topic, `{category id: existing}`. Nothing is fetched: the server
 * answers this only when asked to add a category (`rememberMatch`).
 */
function useMatched(projectId, configId) {
  return (
    useQuery({
      queryKey: trackKeys.matched(projectId, configId),
      queryFn: () => ({}),
      enabled: false,
      staleTime: Infinity,
      gcTime: MATCHED_KEEP_MS,
    }).data || {}
  );
}

function rememberMatch(queryClient, projectId, configId, categoryId, existing) {
  if (!categoryId || !existing?.topic_id) return;
  queryClient.setQueryData(trackKeys.matched(projectId, configId), (prev) => ({
    ...(prev || {}),
    [String(categoryId)]: existing,
  }));
}

/**
 * The menu item. `tracked` is the category's tracked item when it is
 * already in Topics; a category the server said Topics already counts as
 * another topic is remembered. Either way the item reads "Open in Topics"
 * and opens that topic, as the design labels matching rows up front.
 * Extra props (from the Menu) reach the MenuItem, so keyboard focus works.
 */
export const TrackCategoryMenuItem = forwardRef(function TrackCategoryMenuItem(
  {
    projectId,
    config,
    run,
    category,
    lensId = DEFAULT_LENS,
    tracked = null,
    lensName,
    unitOne = "session",
    onClose,
    ...other
  },
  ref,
) {
  const track = useTrackTopic();
  const canAdd = useCanStartRuns();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const name = lensName || topicLens(lensId)?.name || lensId;
  const configId = config?.id || run?.config_id || null;
  // A tracked topic is a live one: without `source=live` the topic page
  // looks the id up in a report's sample instead.
  const topicHref = (lens, topicId) =>
    `${paths.dashboard.insightsHub.topic(projectId, lens, topicId)}?source=live`;
  const lensTopics = (lens) =>
    `${hubPath(projectId, HUB_TABS.TOPICS)}?${new URLSearchParams({ lens })}`;
  const topicsHref = lensTopics(lensId);
  const matched = useMatched(projectId, configId)[String(category?.id ?? "")];
  const lensWords = (lens) =>
    topicLens(lens)?.name || (lens === lensId ? name : lens);

  // Where a category Topics already holds opens, as the design has it: one
  // added from here opens Topics on its lens, one Topics already counted
  // opens that topic.
  let open = null;
  let tip = `Adds it to Topics · ${name}, counted on every new ${unitOne}`;
  if (tracked) {
    open = lensTopics(tracked.lens || lensId);
    tip = tracked.sorting
      ? `In Topics · ${name}. Sorting the last 30 days. Opens Topics.`
      : `In Topics · ${name}. Opens Topics.`;
  } else if (matched) {
    open = topicHref(matched.lens || lensId, matched.topic_id);
    tip = `Topics already counts this as “${matched.name}” in ${lensWords(matched.lens)}. Opens that topic.`;
  }

  // Opening a topic is a read; adding one is a workspace write.
  const blocked = !open && !canAdd;
  if (blocked) tip = VIEWER_CANT_ADD_TOPICS;

  const add = async () => {
    if (blocked) return;
    onClose?.();
    if (open) {
      navigate(open);
      return;
    }
    try {
      const result =
        (await track.mutateAsync({
          project_id: projectId,
          lens: lensId,
          name: String(category?.name ?? "").slice(0, MAX_NAME),
          description: String(category?.description ?? "").slice(
            0,
            MAX_DESCRIPTION,
          ),
          force: false,
          from: {
            kind: "insights",
            config_id: configId,
            run_id: run?.id,
            category_id: category?.id,
          },
        })) || {};
      const existing = result.existing ?? null;
      if (
        result.already_exists &&
        existing &&
        existing.reason !== "same_source"
      ) {
        // The item opens that topic from now on.
        rememberMatch(queryClient, projectId, configId, category?.id, existing);
        const where = lensWords(existing.lens);
        enqueueSnackbar(`Already a topic in ${where}: ${existing.name}`, {
          variant: "info",
          action: toastAction(
            "Open topic",
            topicHref(existing.lens, existing.topic_id),
            navigate,
          ),
        });
      } else if (result.already_exists) {
        enqueueSnackbar(`Already added to Topics · ${name}`, {
          variant: "info",
          action: toastAction(
            "Open topic",
            topicHref(lensId, result.topic_id),
            navigate,
          ),
        });
      } else {
        const near = result.near_duplicate;
        const close = near?.name
          ? `. It looks close to “${near.name}”: merge them in Edit topics if they are the same.`
          : "";
        enqueueSnackbar(
          `Added to Topics · ${name} · sorting the last 30 days${close}`,
          {
            variant: "success",
            action: toastAction("Open Topics", topicsHref, navigate),
          },
        );
      }
      queryClient.invalidateQueries({
        queryKey: trackKeys.tracked(projectId, configId),
      });
      invalidateTopics(queryClient, projectId);
    } catch (error) {
      enqueueSnackbar(
        getSafeActionErrorMessage(
          error,
          "Couldn't add it to Topics. Try again.",
        ),
        { variant: "error" },
      );
    }
  };

  return (
    <Tooltip title={tip} placement="left" arrow describeChild>
      <MenuItem ref={ref} {...other} disabled={blocked} onClick={add} sx={ITEM_SX}>
        <ListItemIcon>
          <Iconify icon={ICON} width={14} />
        </ListItemIcon>
        <ListItemText primary={open ? "Open in Topics" : "Track as a topic"} />
      </MenuItem>
    </Tooltip>
  );
});

TrackCategoryMenuItem.propTypes = {
  projectId: PropTypes.string.isRequired,
  // The report: `{id}` (its config id).
  config: PropTypes.object,
  // The run the category is from: `{id, config_id}`.
  run: PropTypes.object.isRequired,
  category: PropTypes.shape({
    id: PropTypes.string,
    name: PropTypes.string,
    description: PropTypes.string,
  }).isRequired,
  lensId: PropTypes.string,
  tracked: PropTypes.object,
  lensName: PropTypes.string,
  unitOne: PropTypes.string,
  onClose: PropTypes.func,
};

function CategoryTrackingLive({ projectId, configId, reportLens, children }) {
  const mode = useTopicsMode(projectId);
  const config = useTopicsConfig(projectId).data;
  const live = mode === "live";
  const lensId = targetLens(reportLens, config);
  // With the lens, the rows Topics already counts by name come back too and
  // read "Open in Topics" on load, not only after a first click.
  const tracked = useTrackedCategories(projectId, configId, {
    enabled: live,
    lens: lensId,
  });
  const value = useMemo(() => {
    if (!live) return null;
    return {
      lensId,
      lensName: lensNameOf(config, lensId),
      unitOne: config?.unit_label?.one || "session",
      byCategory: new Map(
        (Array.isArray(tracked.data) ? tracked.data : []).map((item) => [
          String(item.category_id),
          item,
        ]),
      ),
    };
  }, [live, lensId, config, tracked.data]);
  return children(value);
}

/**
 * `children(tracking)`: tracking is `{lensId, lensName, unitOne,
 * byCategory: Map(category id → tracked item)}` while Topics is live for
 * the project and the report is open in the Insights hub, else null.
 * Outside the hub, or with the Topics flag off, it reads nothing.
 */
export function CategoryTracking({
  projectId,
  configId,
  reportLens,
  children,
}) {
  const { inHub } = useInsightsHub();
  const topics = useTopicsTabEnabled();
  if (!inHub || !topics || !projectId || !configId) return children(null);
  return (
    <CategoryTrackingLive
      projectId={projectId}
      configId={configId}
      reportLens={reportLens}
    >
      {children}
    </CategoryTrackingLive>
  );
}

CategoryTracking.propTypes = {
  projectId: PropTypes.string,
  configId: PropTypes.string,
  reportLens: PropTypes.string,
  children: PropTypes.func.isRequired,
};

CategoryTrackingLive.propTypes = CategoryTracking.propTypes;

export default TrackCategoryMenuItem;

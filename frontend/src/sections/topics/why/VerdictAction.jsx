import React from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { Box, Button, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { useQuery } from "@tanstack/react-query";
import { liveTopicHref } from "../explore/live/liveModel";
import {
  fetchTopicDetail,
  topicErrorStatus,
  topicRetry,
} from "../explore/api/topicApi";
import { ACTION, templateIdOf, usePromptVersion } from "./whyApi";
import { ROLLBACK_RELEASE } from "./releaseRollback";
import ReplayButton from "./ReplayButton";
import RollbackReleaseButton from "./RollbackRelease";

// The page's one primary button, from primaryAction(): what fits the
// verdict, with where it lands and what to expect in its tooltip. An action
// the page cannot take yet renders nothing.

const buttonProps = (action) => ({
  size: "small",
  variant: "contained",
  color: "primary",
  "data-testid": "why-verdict-action",
  "data-action": action.id,
});

// How long a topic read for "Open <topic>" stands before it is read again.
const TOPIC_FRESH_MS = 5 * 60 * 1000;

function withTip(action, button) {
  if (!action.tip) return button;
  // describeChild keeps the label as the text the button is named by.
  return (
    <Tooltip title={action.tip} describeChild arrow>
      {button}
    </Tooltip>
  );
}

// A link only: the prompt's versions are worked on in Prompts. It opens the
// version's template, so it is not a link until Prompts names it: while
// the read is on its way the button is disabled, and a read that fails or
// names no template shows no button.
function PromptLink({ action, onClicked }) {
  const version = usePromptVersion(action.versionId);
  const templateId = templateIdOf(version.data);
  if (!templateId) {
    if (!version.isPending) return null;
    return (
      <Button {...buttonProps(action)} disabled>
        {action.label}
      </Button>
    );
  }
  return withTip(
    action,
    <Button
      {...buttonProps(action)}
      component={RouterLink}
      to={`${paths.dashboard.workbench}/create/${encodeURIComponent(templateId)}`}
      onClick={() => onClicked?.(action.id)}
    >
      {action.label}
    </Button>,
  );
}

PromptLink.propTypes = {
  action: PropTypes.object.isRequired,
  onClicked: PropTypes.func,
};

// Restore opens its confirmation; the drawer records the restore once
// Prompts has made it. Once the earlier version is the default again, the
// button stays as a disabled "Restored v2.3".
function RestoreButton({ action, onRestore }) {
  const version = action.plan?.restore?.version ?? "";
  if (action.done) {
    return (
      <Tooltip title={`${version} is the default in Prompts`} describeChild>
        {/* Focusable, so the reason shows from the keyboard too. */}
        <Box component="span" tabIndex={0}>
          <Button
            {...buttonProps(action)}
            disabled
            startIcon={<Iconify icon="solar:check-circle-linear" width={14} />}
          >
            {`Restored ${version}`}
          </Button>
        </Box>
      </Tooltip>
    );
  }
  if (!onRestore) return null;
  return withTip(
    action,
    <Button {...buttonProps(action)} onClick={onRestore}>
      {action.label}
    </Button>,
  );
}

RestoreButton.propTypes = {
  action: PropTypes.object.isRequired,
  onRestore: PropTypes.func,
};

// A topic that is gone (merged away or removed since the explanation was
// saved) shows no button rather than one that lands on "Not found": the
// topic is read once, as its page reads it, and never polled.
function TopicLink({ action, projectId, onClicked }) {
  const { lens, topicId } = action.topic;
  const topic = useQuery({
    queryKey: ["why", "openTopic", projectId, topicId],
    queryFn: ({ signal }) => fetchTopicDetail(projectId, topicId, {}, signal),
    retry: topicRetry,
    staleTime: TOPIC_FRESH_MS,
    refetchOnWindowFocus: false,
    meta: { errorHandled: true },
  });
  if (topicErrorStatus(topic.error) === 404) return null;
  return withTip(
    action,
    <Button
      {...buttonProps(action)}
      component={RouterLink}
      to={liveTopicHref(projectId, lens, topicId)}
      onClick={() => onClicked?.(action.id)}
    >
      {action.label}
    </Button>,
  );
}

TopicLink.propTypes = {
  action: PropTypes.object.isRequired,
  projectId: PropTypes.string.isRequired,
  onClicked: PropTypes.func,
};

export default function VerdictAction({
  action,
  onAddMarker,
  onRestore,
  onClicked,
  projectId = null,
  explanation = null,
  onReplayStarted,
}) {
  if (!action) return null;
  if (action.id === ACTION.REPLAY && explanation?.id) {
    return (
      <ReplayButton
        action={action}
        explanationId={String(explanation.id)}
        onClicked={onClicked}
        onStarted={onReplayStarted}
        buttonProps={buttonProps(action)}
      />
    );
  }
  if (action.id === ROLLBACK_RELEASE && action.release && explanation) {
    return (
      <RollbackReleaseButton
        action={action}
        explanation={explanation}
        projectId={projectId ?? undefined}
        onClicked={onClicked}
        buttonProps={buttonProps(action)}
      />
    );
  }
  if (action.id === ACTION.RESTORE_PROMPT) {
    return <RestoreButton action={action} onRestore={onRestore} />;
  }
  if (action.id === ACTION.OPEN_PROMPT) {
    return <PromptLink action={action} onClicked={onClicked} />;
  }
  // The new kind of request's topic, where its fix plan is.
  if (action.id === ACTION.OPEN_TOPIC && projectId && action.topic) {
    return (
      <TopicLink action={action} projectId={projectId} onClicked={onClicked} />
    );
  }
  if (action.id === ACTION.ADD_MARKER && onAddMarker) {
    return withTip(
      action,
      <Button
        {...buttonProps(action)}
        onClick={() => {
          onClicked?.(action.id);
          onAddMarker();
        }}
      >
        {action.label}
      </Button>,
    );
  }
  return null;
}

VerdictAction.propTypes = {
  /**
   * primaryAction(result): `{ id, label, tip, versionId? }`, for Restore
   * `{ id, label, tip, plan, done }`, for a topic `{ id, label, tip, topic:
   * { lens, topicId } }`; or null.
   */
  action: PropTypes.shape({
    id: PropTypes.string.isRequired,
    label: PropTypes.string.isRequired,
    tip: PropTypes.string,
    versionId: PropTypes.string,
    plan: PropTypes.object,
    done: PropTypes.bool,
    // Restore for an agent release: `{ current, previous, at }`.
    release: PropTypes.object,
    topic: PropTypes.shape({
      lens: PropTypes.string.isRequired,
      topicId: PropTypes.string.isRequired,
    }),
  }),
  /** Opens the "Add a release marker" drawer. */
  onAddMarker: PropTypes.func,
  /** Opens Restore's confirmation drawer. */
  onRestore: PropTypes.func,
  /** Called with the action's id when it is clicked. */
  onClicked: PropTypes.func,
  /** The explanation's project, for the topic an action opens. */
  projectId: PropTypes.string,
  /**
   * The completed explanation, for the replay it asks for and the rows the
   * rollback drawer names.
   */
  explanation: PropTypes.object,
  /** Called with the server's answer once a replay starts. */
  onReplayStarted: PropTypes.func,
};

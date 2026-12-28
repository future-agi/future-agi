import PropTypes from "prop-types";
import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { closeSnackbar, enqueueSnackbar } from "notistack";
import {
  Alert,
  Box,
  Button,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";

import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import { paths } from "src/routes/paths";
import {
  useAcceptSourceChanges,
  useSourceChanges,
} from "src/api/simulate-environments/sourceChanges";
import { fToNow } from "src/utils/format-time";
import SideDrawer from "../../components/SideDrawer";
import { REFRESH_COPY as COPY } from "./refresh.constants";

/**
 * A source file changed since the environment's copy of it. Lists the changed
 * rules and rows that touch a scenario, and the scenarios whose cited rule or
 * row is gone. Each is accepted unless rejected; saving makes new versions.
 */
export default function ReviewRefreshDrawer({ envId, source, onClose }) {
  const changes = useSourceChanges(envId, source.source_id);
  const accept = useAcceptSourceChanges(envId, source.source_id);
  const saving = accept.isPending;
  const data = changes.data;
  const items = data ? [...data.changes, ...data.stale] : [];
  let body;
  if (changes.isError) {
    body = (
      <ErrorState
        title={COPY.loadError}
        onRetry={() => changes.refetch()}
        retrying={changes.isFetching}
      />
    );
  } else if (!data) {
    body = <ContentSkeleton variant="panel" />;
  } else if (!items.length) {
    body = <EmptyState title={COPY.empty} description={COPY.emptyBody} />;
  }
  return (
    // Not closable while saving, so the save can't land after a close.
    <SideDrawer
      open
      onClose={saving ? () => {} : onClose}
      closeDisabled={saving}
      width={640}
    >
      <Stack sx={{ height: "100%" }}>
        <Box
          sx={{
            pl: 2.5,
            pr: 6,
            pt: 2,
            pb: 1.25,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography noWrap sx={{ typography: "m1", fontWeight: 600 }}>
            {COPY.title(source.filename)}
          </Typography>
          {data && items.length > 0 && (
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              {COPY.subtitle(
                data.from_version,
                data.to_version,
                fToNow(data.changed_at),
              )}
            </Typography>
          )}
        </Box>
        {body ?? (
          <ReviewBody
            envId={envId}
            data={data}
            accept={accept}
            onClose={onClose}
          />
        )}
      </Stack>
    </SideDrawer>
  );
}

ReviewRefreshDrawer.propTypes = {
  envId: PropTypes.string.isRequired,
  source: PropTypes.shape({
    source_id: PropTypes.string.isRequired,
    filename: PropTypes.string,
  }).isRequired,
  onClose: PropTypes.func.isRequired,
};

function ReviewBody({ envId, data, accept, onClose }) {
  const navigate = useNavigate();
  const [rejected, setRejected] = useState(() => new Set());
  const kept = (one) => !rejected.has(one.id);
  const changes = data.changes.filter(kept);
  const stale = data.stale.filter(kept);
  const count = changes.length + stale.length;

  const decide = (id, value) => {
    if (!value) return;
    setRejected((current) => {
      const next = new Set(current);
      if (value === "reject") next.add(id);
      else next.delete(id);
      return next;
    });
  };

  const save = () =>
    accept.mutate(
      {
        accepted: [...changes, ...stale].map((one) => one.id),
        expectedVersionId: data.expected_environment_version_id,
      },
      {
        onSuccess: ({ environment_version: env, suite_version: suite }) => {
          const history = `${paths.dashboard.simulate.environments.workspaceTab(
            envId,
            "versions",
          )}&version=${env ? `environment:${env.id}` : `suite:${suite?.id}`}`;
          enqueueSnackbar(COPY.saved(env?.label, suite?.label), {
            variant: "success",
            // Long enough to reach the button.
            autoHideDuration: 8000,
            action: (key) => (
              <Button
                size="small"
                color="inherit"
                onClick={() => {
                  closeSnackbar(key);
                  navigate(history);
                }}
              >
                {COPY.viewHistory}
              </Button>
            ),
          });
          onClose();
        },
      },
    );

  const decision = (one, label) => (
    <ToggleButtonGroup
      size="small"
      exclusive
      value={kept(one) ? "accept" : "reject"}
      disabled={accept.isPending}
      onChange={(_, value) => decide(one.id, value)}
      aria-label={label}
      sx={{ alignSelf: "flex-start", flexShrink: 0 }}
    >
      <ToggleButton value="accept">{COPY.accept}</ToggleButton>
      <ToggleButton value="reject">{COPY.reject}</ToggleButton>
    </ToggleButtonGroup>
  );

  return (
    <>
      <Box sx={{ flex: 1, minHeight: 0, overflowY: "auto" }}>
        {data.changes.length > 0 && (
          <Group title={COPY.changed(data.changes.length)}>
            {data.changes.map((one) => (
              <Item
                key={one.id}
                title={COPY.cite(one.ref)}
                action={decision(one, COPY.decide(COPY.cite(one.ref)))}
              >
                {one.before && (
                  <Typography
                    component="del"
                    sx={{ typography: "s1", color: "text.tertiary" }}
                  >
                    {one.before}
                  </Typography>
                )}
                {one.after && (
                  <Typography sx={{ typography: "s1" }}>{one.after}</Typography>
                )}
                <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                  {COPY.affects(one.scenarios.map((s) => s.name))}
                </Typography>
              </Item>
            ))}
          </Group>
        )}
        {data.stale.length > 0 && (
          <Group title={COPY.stale(data.stale.length)}>
            {data.stale.map((one) => (
              <Item
                key={one.id}
                title={one.name}
                action={decision(one, COPY.decide(one.name))}
              >
                <Typography sx={{ typography: "s1" }}>
                  {COPY.staleReason(one.ref)}
                </Typography>
                {one.before && (
                  <Typography
                    component="del"
                    sx={{ typography: "s1", color: "text.tertiary" }}
                  >
                    {one.before}
                  </Typography>
                )}
                {one.after && (
                  <Typography sx={{ typography: "s1" }}>{one.after}</Typography>
                )}
              </Item>
            ))}
          </Group>
        )}
      </Box>
      {accept.isError && (
        <Alert severity="error" sx={{ mx: 2.5, mb: 1.5 }}>
          {accept.error?.detail || accept.error?.message || COPY.saveError}
        </Alert>
      )}
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{
          px: 2.5,
          py: 1.25,
          borderTop: "1px solid",
          borderColor: "divider",
        }}
      >
        <Typography
          aria-live="polite"
          sx={{ typography: "s3", color: "text.secondary", flex: 1 }}
        >
          {COPY.accepted(count, data.changes.length + data.stale.length)}
          {count > 0 &&
            ` · ${COPY.creates(
              changes.length > 0,
              stale.length > 0 || changes.some((one) => one.scenarios.length),
            )}`}
        </Typography>
        <Button
          size="small"
          variant="outlined"
          disabled={accept.isPending}
          onClick={onClose}
        >
          {COPY.cancel}
        </Button>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={accept.isPending || !count}
          onClick={save}
        >
          {accept.isPending ? COPY.saving : COPY.save}
        </Button>
      </Stack>
    </>
  );
}
ReviewBody.propTypes = {
  envId: PropTypes.string.isRequired,
  data: PropTypes.object.isRequired,
  accept: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
};

function Group({ title, children }) {
  return (
    <Box component="section" aria-label={title}>
      <Typography
        component="h3"
        sx={{ typography: "m3", px: 2.5, pt: 2, pb: 0.5 }}
      >
        {title}
      </Typography>
      {children}
    </Box>
  );
}
Group.propTypes = { title: PropTypes.string, children: PropTypes.node };

function Item({ title, action, children }) {
  return (
    <Stack
      direction="row"
      spacing={2}
      sx={{
        px: 2.5,
        py: 1.25,
        borderBottom: "1px solid",
        borderColor: "divider",
      }}
    >
      <Stack spacing={0.5} sx={{ flex: 1, minWidth: 0 }}>
        <Typography sx={{ typography: "s1", fontWeight: 600 }}>
          {title}
        </Typography>
        {children}
      </Stack>
      {action}
    </Stack>
  );
}
Item.propTypes = {
  title: PropTypes.string,
  action: PropTypes.node,
  children: PropTypes.node,
};

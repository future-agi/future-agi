import PropTypes from "prop-types";
import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { closeSnackbar, enqueueSnackbar } from "notistack";
import { Alert, Box, Button, Checkbox, Stack, Typography } from "@mui/material";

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
 * row is gone. Each is ticked to go in, as in Review changes; an unticked one
 * keeps the current text. Applying makes new versions.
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
  const [left, setLeft] = useState(() => new Set());
  const kept = (one) => !left.has(one.id);
  const changes = data.changes.filter(kept);
  const stale = data.stale.filter(kept);
  const count = changes.length + stale.length;

  const include = (ids, on) =>
    setLeft((current) => {
      const next = new Set(current);
      ids.forEach((id) => (on ? next.delete(id) : next.add(id)));
      return next;
    });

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

  const group = (list, title) => ({
    title,
    included: list.filter(kept).length,
    total: list.length,
    disabled: accept.isPending,
    onInclude: (on) =>
      include(
        list.map((one) => one.id),
        on,
      ),
  });
  const item = (one, name) => ({
    title: name,
    included: kept(one),
    disabled: accept.isPending,
    before: one.before,
    after: one.after,
    onInclude: (on) => include([one.id], on),
  });

  return (
    <>
      <Stack
        spacing={2}
        sx={{ flex: 1, minHeight: 0, overflowY: "auto", p: 2 }}
      >
        {data.changes.length > 0 && (
          <Group {...group(data.changes, COPY.changed(data.changes.length))}>
            {data.changes.map((one) => (
              <Item
                key={one.id}
                {...item(one, COPY.cite(one.ref))}
                note={COPY.affects(one.scenarios.map((s) => s.name))}
                keptNote={COPY.keptText}
              />
            ))}
          </Group>
        )}
        {data.stale.length > 0 && (
          <Group {...group(data.stale, COPY.stale(data.stale.length))}>
            {data.stale.map((one) => (
              <Item
                key={one.id}
                {...item(one, one.name)}
                reason={COPY.staleReason(one.ref)}
                keptNote={COPY.keptScenario}
              />
            ))}
          </Group>
        )}
      </Stack>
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
          {COPY.selected(count, data.changes.length + data.stale.length)}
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
          {accept.isPending ? COPY.applying : COPY.apply(count)}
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

function Group({ title, included, total, disabled, onInclude, children }) {
  return (
    <Box component="section" aria-label={title}>
      <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 0.5 }}>
        <Checkbox
          size="small"
          checked={included === total}
          indeterminate={included > 0 && included < total}
          disabled={disabled}
          onChange={() => onInclude(included < total)}
          inputProps={{ "aria-label": COPY.includeAll(title) }}
          sx={{ p: 0.5, ml: 1 }}
        />
        <Typography component="h3" sx={{ typography: "m3" }}>
          {title}
        </Typography>
      </Stack>
      <Box
        sx={{ border: "1px solid", borderColor: "divider", borderRadius: 1 }}
      >
        {children}
      </Box>
    </Box>
  );
}
Group.propTypes = {
  title: PropTypes.string,
  included: PropTypes.number,
  total: PropTypes.number,
  disabled: PropTypes.bool,
  onInclude: PropTypes.func,
  children: PropTypes.node,
};

/** One change. The whole row is the checkbox's label, so a click anywhere ticks it. */
function Item({
  title,
  reason,
  before,
  after,
  note,
  keptNote,
  included,
  disabled,
  onInclude,
}) {
  return (
    <Stack
      component="label"
      direction="row"
      alignItems="flex-start"
      spacing={1}
      sx={{
        px: 1,
        py: 1.25,
        cursor: disabled ? "default" : "pointer",
        "&:hover": { bgcolor: "action.hover" },
        "& + &": { borderTop: "1px solid", borderColor: "divider" },
      }}
    >
      <Checkbox
        size="small"
        checked={included}
        disabled={disabled}
        onChange={(event) => onInclude(event.target.checked)}
        inputProps={{ "aria-label": COPY.include(title) }}
        sx={{ p: 0.5, mt: -0.375, flexShrink: 0 }}
      />
      <Stack spacing={0.5} sx={{ flex: 1, minWidth: 0 }}>
        <Typography sx={{ typography: "s1", fontWeight: 600 }}>
          {title}
        </Typography>
        {reason && (
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {reason}
          </Typography>
        )}
        {before && <Line sign="−" text={before} included={included} />}
        {after && <Line sign="+" text={after} included={included} />}
        {(!included || note) && (
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {included ? note : keptNote}
          </Typography>
        )}
      </Stack>
    </Stack>
  );
}
Item.propTypes = {
  title: PropTypes.string,
  reason: PropTypes.string,
  before: PropTypes.string,
  after: PropTypes.string,
  note: PropTypes.string,
  keptNote: PropTypes.string,
  included: PropTypes.bool,
  disabled: PropTypes.bool,
  onInclude: PropTypes.func,
};

// The old text goes and the new comes in. On an unticked change it is the other
// way round: the old text stays, and the new is struck through.
function Line({ sign, text, included }) {
  const removed = sign === "−";
  const struck = removed === included;
  return (
    <Stack direction="row" spacing={1} alignItems="baseline">
      <Typography
        role="img"
        aria-label={removed ? COPY.removed : COPY.added}
        sx={{
          typography: "code_sm",
          fontWeight: 600,
          width: 10,
          flexShrink: 0,
          color: removed ? "status.danger.fg" : "status.success.fg",
          // Nothing is removed or added on an unticked change.
          visibility: included ? "visible" : "hidden",
        }}
      >
        {sign}
      </Typography>
      <Typography
        component={struck ? "del" : "span"}
        sx={{
          typography: "s1",
          minWidth: 0,
          color: struck ? "text.tertiary" : "text.primary",
        }}
      >
        {text}
      </Typography>
    </Stack>
  );
}
Line.propTypes = {
  sign: PropTypes.string,
  text: PropTypes.string,
  included: PropTypes.bool,
};

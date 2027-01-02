import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import { enqueueSnackbar } from "notistack";
import { Alert, Box, Button, Checkbox, Stack, Typography } from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import {
  sourceSummaryKey,
  useAcceptSourceChanges,
  useEnvironmentSourceReview,
  useSourceChanges,
} from "src/api/simulate-environments/sourceImports";
import { draftsKey } from "src/api/simulate-environments/versions";
import SideDrawer from "../../components/SideDrawer";
import { SOURCES_COPY } from "./sources.constants";

const COPY = SOURCES_COPY.refresh;

// A refresh review is done once it is accepted and its finish step has run,
// or once it is cancelled.
const refreshPending = (review) =>
  !review ||
  ["reading", "accepting"].includes(review.state) ||
  (review.state === "accepted" && !review.refresh);

/**
 * A Knowledge base file changed since the environment's copy of it. Lists the
 * changes and the scenarios that cite a part no longer in the file. Each item
 * is ticked to go in, as in Review changes; an unticked one keeps the current
 * text. Applying makes new environment and scenario versions.
 */
export default function ReviewRefreshDrawer({ envId, source, onClose }) {
  const changes = useSourceChanges(envId, source.source_id);
  const accept = useAcceptSourceChanges(envId);
  const [reviewId, setReviewId] = useState(null);
  const { data: review } = useEnvironmentSourceReview(reviewId, {
    isActive: refreshPending,
  });
  const busy =
    accept.isPending || (Boolean(reviewId) && refreshPending(review));
  const data = changes.data;
  const total = data ? data.changes.length + data.stale.length : 0;
  let body;
  if (changes.isError) {
    body = (
      <ErrorState
        title={COPY.loadError}
        detail={changes.error?.message}
        onRetry={() => changes.refetch()}
        retrying={changes.isFetching}
      />
    );
  } else if (!data) {
    body = <ContentSkeleton variant="panel" />;
  } else if (!total) {
    body = (
      <EmptyState
        variant="no-results"
        title={COPY.empty}
        description={COPY.emptyBody}
      />
    );
  }
  return (
    // Not closable while applying, so the result can't land after a close.
    <SideDrawer
      open
      onClose={busy ? () => {} : onClose}
      closeDisabled={busy}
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
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {COPY.subtitle}
          </Typography>
        </Box>
        {body ?? (
          <ReviewBody
            envId={envId}
            sourceId={source.source_id}
            data={data}
            accept={accept}
            reviewId={reviewId}
            review={review}
            busy={busy}
            onReview={setReviewId}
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

function ReviewBody({
  envId,
  sourceId,
  data,
  accept,
  reviewId,
  review,
  busy,
  onReview,
  onClose,
}) {
  const queryClient = useQueryClient();
  const [left, setLeft] = useState(() => new Set());
  const ticked = (one) => !left.has(one.id);
  const changes = data.changes.filter(ticked);
  const stale = data.stale.filter(ticked);
  const count = changes.length + stale.length;
  const failed = review?.state === "cancelled" ? review : null;

  const finished = useRef(false);
  useEffect(() => {
    if (finished.current || !reviewId || refreshPending(review)) return;
    finished.current = true;
    queryClient.invalidateQueries({ queryKey: sourceSummaryKey(envId) });
    queryClient.invalidateQueries({ queryKey: draftsKey(envId) });
    if (review.state !== "accepted") return;
    enqueueSnackbar(
      review.refresh.saved
        ? COPY.savedAs(COPY.saved(review.refresh))
        : COPY.leftOpen,
      { variant: review.refresh.saved ? "success" : "info" },
    );
    onClose();
  }, [envId, onClose, queryClient, review, reviewId]);

  const include = (ids, on) =>
    setLeft((current) => {
      const next = new Set(current);
      ids.forEach((id) => (on ? next.delete(id) : next.add(id)));
      return next;
    });

  const apply = () => {
    finished.current = false;
    onReview(null);
    accept.mutate(
      {
        sourceId,
        accepted: [...changes, ...stale].map((one) => one.id),
        basis: data.basis,
      },
      { onSuccess: (pending) => onReview(pending.review_id) },
    );
  };

  const group = (list, title, singleDisabled = false) => ({
    title,
    ticked: list.filter(ticked).length,
    total: list.length,
    disabled: busy,
    singleDisabled: busy || singleDisabled,
    onInclude: (on) =>
      include(
        list.map((one) => one.id),
        on,
      ),
  });
  const item = (one, title, disabled) => ({
    title,
    ticked: ticked(one),
    disabled,
    onInclude: (on) => include([one.id], on),
  });
  const changeGroup = group(
    data.changes,
    COPY.changes(data.changes.length),
    !data.partial_allowed,
  );
  const staleGroup = group(data.stale, COPY.stale(data.stale.length));

  return (
    <>
      <Stack
        spacing={2}
        sx={{ flex: 1, minHeight: 0, overflowY: "auto", p: 2 }}
      >
        {data.changes.length > 0 && (
          <Group {...changeGroup}>
            {!data.partial_allowed && (
              <Typography
                sx={{ typography: "s3", color: "text.secondary", px: 1, py: 1 }}
              >
                {COPY.wholeFile}
              </Typography>
            )}
            {data.changes.map((one) => (
              <Item
                key={one.id}
                {...item(
                  one,
                  COPY.changeTitle(one),
                  changeGroup.singleDisabled,
                )}
                before={one.before}
                after={one.after}
                note={COPY.affects(one.scenarios)}
                keptNote={COPY.keptText}
              />
            ))}
          </Group>
        )}
        {data.stale.length > 0 && (
          <Group {...staleGroup}>
            {data.stale.map((one) => (
              <Item
                key={one.id}
                {...item(one, one.name, staleGroup.singleDisabled)}
                reason={COPY.staleReason(one.location)}
                before={one.before}
                keptNote={COPY.keptScenario}
              />
            ))}
          </Group>
        )}
      </Stack>
      {(accept.isError || failed) && (
        <Alert severity="error" sx={{ mx: 2.5, mb: 1.5 }}>
          {failed
            ? COPY.failed(failed.acceptance_error)
            : accept.error?.message || COPY.failed()}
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
          {count > 0 &&
            (data.saves_as_versions
              ? COPY.creates(data.next_versions, stale.length > 0)
              : COPY.toDraft)}
        </Typography>
        <Button
          size="small"
          variant="outlined"
          disabled={busy}
          onClick={onClose}
        >
          {COPY.cancel}
        </Button>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={busy || !count}
          onClick={apply}
        >
          {busy ? COPY.applying : COPY.apply(count)}
        </Button>
      </Stack>
    </>
  );
}
ReviewBody.propTypes = {
  envId: PropTypes.string.isRequired,
  sourceId: PropTypes.string.isRequired,
  data: PropTypes.shape({
    changes: PropTypes.array.isRequired,
    stale: PropTypes.array.isRequired,
    partial_allowed: PropTypes.bool,
    saves_as_versions: PropTypes.bool,
    next_versions: PropTypes.object,
    basis: PropTypes.object.isRequired,
  }).isRequired,
  accept: PropTypes.object.isRequired,
  reviewId: PropTypes.string,
  review: PropTypes.object,
  busy: PropTypes.bool,
  onReview: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};

function Group({ title, ticked, total, disabled, onInclude, children }) {
  return (
    <Box component="section" aria-label={title}>
      <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 0.5 }}>
        <Checkbox
          size="small"
          checked={ticked === total}
          indeterminate={ticked > 0 && ticked < total}
          disabled={disabled}
          onChange={() => onInclude(ticked < total)}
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
  ticked: PropTypes.number,
  total: PropTypes.number,
  disabled: PropTypes.bool,
  onInclude: PropTypes.func,
  children: PropTypes.node,
};

/** One item. The whole row is the checkbox's label, so a click anywhere ticks it. */
function Item({
  title,
  reason,
  before,
  after,
  note,
  keptNote,
  ticked,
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
        "&:hover": { bgcolor: disabled ? undefined : "action.hover" },
        "& + &": { borderTop: "1px solid", borderColor: "divider" },
      }}
    >
      <Checkbox
        size="small"
        checked={ticked}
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
        {before && <Line removed text={before} ticked={ticked} />}
        {after && <Line removed={false} text={after} ticked={ticked} />}
        {(!ticked || note) && (
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {ticked ? note : keptNote}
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
  ticked: PropTypes.bool,
  disabled: PropTypes.bool,
  onInclude: PropTypes.func,
};

// Ticked, the old text goes and the new comes in. Unticked, the old text is
// kept and the new is struck through.
function Line({ removed, text, ticked }) {
  const struck = removed === ticked;
  return (
    <Stack direction="row" spacing={1} alignItems="baseline">
      <Typography
        role="img"
        aria-label={removed ? COPY.removedSign : COPY.addedSign}
        sx={{
          typography: "code_sm",
          fontWeight: 600,
          width: 10,
          flexShrink: 0,
          color: removed ? "status.danger.fg" : "status.success.fg",
          // Nothing is removed or added on an unticked item.
          visibility: ticked ? "visible" : "hidden",
        }}
      >
        {removed ? "−" : "+"}
      </Typography>
      <Typography
        component={struck ? "del" : "span"}
        sx={{
          typography: "s1",
          minWidth: 0,
          whiteSpace: "pre-wrap",
          color: struck ? "text.tertiary" : "text.primary",
        }}
      >
        {text}
      </Typography>
    </Stack>
  );
}
Line.propTypes = {
  removed: PropTypes.bool,
  text: PropTypes.string,
  ticked: PropTypes.bool,
};

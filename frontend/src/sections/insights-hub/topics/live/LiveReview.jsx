import React, { useState } from "react";
import ClosableDialog from "src/components/custom-dialog/closable-dialog";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  DialogTitle,
  DialogContent,
  DialogActions,
  Skeleton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { useTopicReview, useReviewDecision } from "../api/reviewApi";
import { errorMessage } from "../api/configApi";
import { panel, titleStyle } from "../TopicAttention";
import { shortDay } from "../exploreModel";

function Suggestion({ item, projectId, canWrite, onDone }) {
  const decision = useReviewDecision();
  const [name, setName] = useState(item.name);
  const [merge, setMerge] = useState(false);
  const daily = item.daily ?? [],
    peak = Math.max(1, ...daily);
  const choose = async (action) => {
    try {
      await decision.mutateAsync({
        projectId,
        itemId: item.id,
        action,
        into: action === "merge" ? item.merge_suggestion.topic_id : null,
        name: action === "accept" ? name.trim() : null,
      });
      onDone(action);
    } catch (err) {
      enqueueSnackbar(errorMessage(err, "Could not update this suggestion."), {
        variant: "error",
      });
    }
  };
  return (
    <Stack sx={{ ...panel, p: 2 }} gap={1.25}>
      <Stack
        direction="row"
        gap={1}
        alignItems="center"
        justifyContent="space-between"
      >
        <Typography sx={{ ...titleStyle, overflowWrap: "anywhere" }}>
          {item.name}
        </Typography>
        <Typography variant="s1" color="text.secondary" noWrap>
          {formatCount(item.sessions)} · {shortDay(item.first_seen)}
        </Typography>
      </Stack>
      {daily.length > 0 && (
        <Stack
          direction="row"
          alignItems="end"
          gap={0.5}
          sx={{ height: 40 }}
          role="img"
          aria-label={`Daily counts: ${daily.join(", ")}`}
        >
          {daily.map((n, i) => (
            <Box
              key={i}
              sx={{
                flex: 1,
                height: `${(100 * n) / peak}%`,
                borderRadius: "2px 2px 0 0",
                bgcolor: "primary.main",
                opacity: 0.6,
              }}
              title={String(n)}
            />
          ))}
        </Stack>
      )}
      {item.quotes?.slice(0, 2).map(({ quote }, i) => (
        <Typography
          key={i}
          variant="s1"
          color="text.secondary"
          sx={{ overflowWrap: "anywhere" }}
        >
          “{quote}”
        </Typography>
      ))}
      {canWrite && (
        <>
          {merge ? (
            <Typography variant="body2">
              Merge into {item.merge_suggestion.name}?
            </Typography>
          ) : (
            <TextField
              size="small"
              label="Topic name"
              value={name}
              onChange={(e) => setName(e.target.value)}
              inputProps={{ maxLength: 255 }}
            />
          )}
          <Stack direction="row" alignItems="center" gap={1} flexWrap="wrap">
            {merge ? (
              <Button size="small" onClick={() => setMerge(false)}>
                Back
              </Button>
            ) : (
              <>
                <Button
                  color="inherit"
                  disabled={decision.isPending}
                  size="small"
                  onClick={() => choose("ignore")}
                >
                  Ignore
                </Button>
                {item.merge_suggestion && (
                  <Button
                    disabled={decision.isPending}
                    size="small"
                    onClick={() => setMerge(true)}
                  >
                    Merge…
                  </Button>
                )}
              </>
            )}
            <Box sx={{ flex: 1 }} />
            <Button
              size="small"
              variant="contained"
              color="inherit"
              disabled={decision.isPending || (!merge && !name.trim())}
              onClick={() => choose(merge ? "merge" : "accept")}
            >
              {merge ? "Confirm merge" : "Add topic"}
            </Button>
          </Stack>
        </>
      )}
    </Stack>
  );
}
Suggestion.propTypes = {
  item: PropTypes.object.isRequired,
  projectId: PropTypes.string.isRequired,
  canWrite: PropTypes.bool,
  onDone: PropTypes.func.isRequired,
};

export default function LiveReview({ projectId, onClose }) {
  const query = useTopicReview(projectId);
  const canWrite = useCanStartRuns();
  const [limit, setLimit] = useState(12);
  const items = query.data?.items ?? [];
  return (
    <ClosableDialog
      open
      onClose={onClose}
      fullWidth
      maxWidth="sm"
      aria-labelledby="review-topics"
    >
      <DialogTitle id="review-topics">Review suggestions</DialogTitle>
      <DialogContent>
        <Stack gap={1.5}>
          {query.isLoading ? (
            <Skeleton variant="rounded" height={180} />
          ) : query.isError ? (
            <Alert
              severity="warning"
              action={<Button onClick={() => query.refetch()}>Retry</Button>}
            >
              Could not load suggestions.
            </Alert>
          ) : items.length ? (
            items.slice(0, limit).map((item) => (
              <Suggestion
                key={item.id}
                item={item}
                projectId={projectId}
                canWrite={canWrite}
                onDone={(action) =>
                  enqueueSnackbar(
                    {
                      accept: "Topic added",
                      merge: "Topic merged",
                      ignore: "Suggestion ignored",
                    }[action],
                    { variant: "success" },
                  )
                }
              />
            ))
          ) : (
            <Typography variant="body2">No new suggestions</Typography>
          )}
          {!query.isError && items.length > limit && (
            <Button onClick={() => setLimit(limit + 12)}>Show more</Button>
          )}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Done</Button>
      </DialogActions>
    </ClosableDialog>
  );
}
LiveReview.propTypes = {
  projectId: PropTypes.string.isRequired,
  onClose: PropTypes.func.isRequired,
};

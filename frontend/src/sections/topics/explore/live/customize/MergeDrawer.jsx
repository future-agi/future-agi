import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  FormControlLabel,
  Radio,
  RadioGroup,
  Stack,
  Typography,
} from "@mui/material";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import OutcomeBar, { OutcomeLegend } from "../../OutcomeBars";
import CustomizeDrawer from "./CustomizeDrawer";
import { largest, mergeable, mergedTopic } from "./editModel";

// Merge N topics: what the merged topic will hold (its units and how they
// ended), the name it keeps, and Merge. Topics still sorting are left out.
// `onMerge(sources, target)` sends the change and resolves truthy once saved.

const tabular = { fontVariantNumeric: "tabular-nums" };

export default function MergeDrawer({
  topics,
  lensName,
  units,
  labels,
  onMerge,
  onClose,
}) {
  const { ready, skipped } = mergeable(topics);
  const [keep, setKeep] = useState(() => largest(ready)?.id ?? null);
  const [pending, setPending] = useState(false);
  const target = ready.find((t) => t.id === keep) ?? largest(ready);
  const merged = mergedTopic(ready, target?.name ?? "");
  const total = Math.max(1, merged.sessions);
  const enough = ready.length >= 2;
  const merge = async () => {
    if (!enough || pending) return;
    setPending(true);
    const sources = ready.filter((t) => t.id !== target.id);
    const done = await onMerge(sources, target);
    setPending(false);
    if (done) onClose();
  };
  return (
    <CustomizeDrawer
      title={`Merge ${ready.length} topics`}
      subtitle={lensName}
      width={480}
      onClose={onClose}
      footer={
        <>
          <Box sx={{ flex: 1 }} />
          <Button color="inherit" onClick={onClose}>
            Cancel
          </Button>
          <Button
            variant="contained"
            color="primary"
            disabled={!enough || pending}
            onClick={merge}
          >
            {pending ? "Merging…" : "Merge"}
          </Button>
        </>
      }
    >
      <Stack gap={2}>
        {enough ? (
          <Box
            sx={{ border: 1, borderColor: "divider", borderRadius: 1, p: 1.5 }}
          >
            <Stack direction="row" alignItems="center" gap={1} sx={{ mb: 1 }}>
              <Typography variant="s1" sx={{ fontWeight: 500 }}>
                After the merge
              </Typography>
              <Box sx={{ flex: 1 }} />
              <Typography variant="s1" color="text.secondary" sx={tabular}>
                {formatCount(merged.sessions)} {units.many}
              </Typography>
            </Stack>
            <OutcomeBar
              topic={merged}
              max={total}
              soft
              labels={labels}
              units={units}
            />
            {merged.outcomes && (
              <Box sx={{ mt: 1 }}>
                <OutcomeLegend topics={[merged]} soft live labels={labels} />
              </Box>
            )}
          </Box>
        ) : (
          <Typography variant="s1" color="text.secondary">
            Pick at least 2 topics that have finished sorting to merge them.
          </Typography>
        )}
        {enough && (
          <Box>
            <Typography
              variant="s1"
              component="h3"
              sx={{ fontWeight: 500, mb: 1 }}
              id="merge-keep-name"
            >
              Keep this name
            </Typography>
            <RadioGroup
              aria-labelledby="merge-keep-name"
              value={target?.id ?? ""}
              onChange={(_, id) => setKeep(id)}
            >
              <Stack gap={1}>
                {ready.map((topic) => (
                  <Box
                    key={topic.id}
                    sx={{
                      border: 1,
                      borderRadius: 1,
                      px: 1.5,
                      pb: 1.25,
                      borderColor:
                        topic.id === target?.id ? "text.secondary" : "divider",
                    }}
                  >
                    <Stack direction="row" alignItems="center" gap={1}>
                      <FormControlLabel
                        value={topic.id}
                        control={<Radio size="small" />}
                        label={topic.name}
                        sx={{ flex: 1, minWidth: 0, mr: 0 }}
                      />
                      <Typography
                        variant="s1"
                        color="text.secondary"
                        sx={tabular}
                      >
                        {formatCount(topic.sessions ?? 0)}
                      </Typography>
                    </Stack>
                    <OutcomeBar
                      topic={topic}
                      max={total}
                      soft
                      labels={labels}
                      units={units}
                    />
                  </Box>
                ))}
              </Stack>
            </RadioGroup>
          </Box>
        )}
        {skipped > 0 && (
          <Typography variant="s3" color="text.secondary">
            {skipped === 1
              ? "1 selected topic is still sorting and is left out."
              : `${skipped} selected topics are still sorting and are left out.`}
          </Typography>
        )}
      </Stack>
    </CustomizeDrawer>
  );
}

MergeDrawer.propTypes = {
  topics: PropTypes.arrayOf(PropTypes.object).isRequired,
  lensName: PropTypes.string.isRequired,
  units: PropTypes.shape({
    one: PropTypes.string,
    many: PropTypes.string,
  }).isRequired,
  labels: PropTypes.object,
  onMerge: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};

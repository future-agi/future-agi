import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Chip,
  LinearProgress,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { errorMessage } from "../../api/configApi";
import CustomizeDrawer from "./CustomizeDrawer";
import { previewOwnTopic } from "./customizeApi";
import { CountBars, DailyBars, InfoTip, StepHeading } from "./customizeParts";
import { previewBody } from "./editModel";

// Add your own topic: a name, an optional description and up to 3 phrases
// the way users write them. As you type, the preview reads how many units a
// week match by wording, by day, which topics hold them today, and 5 of them.
// It only embeds what was typed (no model call), and waits for a pause in
// typing. Add topic sorts the last 30 days into it. A model does that by what
// they mean, which can find many more; a project read without one uses the
// preview's own rule. So the preview says what it counts.

const PAUSE_MS = 700;
const MAX_EXAMPLES = 3;
const PLACEHOLDERS = [
  "e.g. “Can you match this price?”",
  "e.g. “It is cheaper on another site”",
  "e.g. “Do you price match?”",
];

function Preview({ state, units, basic }) {
  if (!state)
    return (
      <Typography variant="s1" color="text.secondary">
        Type a name to preview
      </Typography>
    );
  if (state.loading && !state.data)
    return <LinearProgress aria-label="Reading matching sessions" />;
  if (state.error) return <Alert severity="warning">{state.error}</Alert>;
  const data = state.data;
  const daily = (data.daily ?? []).map((d) => d.sessions ?? 0);
  const sorted = (data.sorted_today ?? []).map((t) => ({
    key: t.topic_id ?? "other",
    label: t.name,
    value: t.sessions,
  }));
  return (
    <Stack gap={2} sx={{ opacity: state.loading ? 0.6 : 1 }}>
      <Stack direction="row" alignItems="flex-end" gap={2}>
        <Box>
          <Typography variant="m1" component="p" sx={{ fontWeight: 600 }}>
            {formatCount(data.weekly_matches ?? 0)}
          </Typography>
          <Typography variant="s3" color="text.secondary">
            {units.many} a week match by wording alone
          </Typography>
        </Box>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <DailyBars
            values={daily}
            label={`${units.many} a day that match by wording, over the last 14 days`}
          />
        </Box>
      </Stack>
      <Typography variant="s1" color="text.secondary">
        {basic
          ? `This project is read without a model: adding the topic matches the ${units.many} of the last 30 days by wording too.`
          : `Adding the topic compares the ${units.many} of the last 30 days with its name and description, and can find many more.`}
      </Typography>
      {sorted.length > 0 && (
        <Box>
          <Typography variant="s1" sx={{ fontWeight: 500, mb: 1 }}>
            Sorted today in
          </Typography>
          <CountBars items={sorted} />
        </Box>
      )}
      {(data.examples ?? []).length > 0 && (
        <Stack gap={1} component="ul" sx={{ m: 0, p: 0, listStyle: "none" }}>
          {data.examples.slice(0, 5).map((example) => (
            <Stack
              component="li"
              key={example.unit_id}
              direction="row"
              alignItems="center"
              gap={1}
            >
              <Typography variant="s1" noWrap sx={{ flex: 1, minWidth: 0 }}>
                “{example.excerpt}”
              </Typography>
              <Iconify icon="solar:arrow-right-linear" width={13} />
              <Chip
                size="small"
                variant="outlined"
                label={`now in ${example.from_topic?.name ?? "Other"}`}
              />
            </Stack>
          ))}
        </Stack>
      )}
    </Stack>
  );
}
Preview.propTypes = {
  state: PropTypes.object,
  units: PropTypes.object.isRequired,
  basic: PropTypes.bool,
};

export default function AddTopicDrawer({
  projectId,
  lens,
  units,
  basic = false,
  onAdd,
  onClose,
}) {
  const [form, setForm] = useState({
    name: "",
    description: "",
    examples: ["", "", ""],
  });
  const [state, setState] = useState(null);
  const [pending, setPending] = useState(false);
  const last = useRef("");
  const body = previewBody(projectId, lens.id, form);
  const key = body ? JSON.stringify(body) : "";
  useEffect(() => {
    if (!key) {
      last.current = "";
      setState(null);
      return undefined;
    }
    if (key === last.current) return undefined;
    const controller = new AbortController();
    const timer = setTimeout(() => {
      last.current = key;
      setState((before) => ({ data: before?.data, loading: true }));
      previewOwnTopic(JSON.parse(key), controller.signal)
        .then((data) => setState({ data }))
        .catch((error) => {
          if (controller.signal.aborted) return;
          last.current = "";
          setState({
            error: errorMessage(error, "Could not read the preview."),
          });
        });
    }, PAUSE_MS);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [key]);
  const set = (field) => (event) =>
    setForm((before) => ({ ...before, [field]: event.target.value }));
  const setExample = (i) => (event) => {
    const value = event.target.value;
    setForm((before) => {
      const examples = [...before.examples];
      examples[i] = value;
      return { ...before, examples };
    });
  };
  const name = form.name.trim();
  const add = async () => {
    if (!name || pending) return;
    setPending(true);
    const done = await onAdd({
      name,
      description: form.description.trim(),
      examples: form.examples
        .map((e) => e.trim())
        .filter(Boolean)
        .slice(0, MAX_EXAMPLES),
    });
    setPending(false);
    if (done) onClose();
  };
  return (
    <CustomizeDrawer
      title="Add your own topic"
      subtitle={lens.name}
      width={640}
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
            disabled={!name || pending}
            onClick={add}
          >
            {pending ? "Adding…" : "Add topic"}
          </Button>
        </>
      }
    >
      <Stack gap={2.5}>
        <Stack gap={1.5}>
          <TextField
            size="small"
            label="Name"
            value={form.name}
            onChange={set("name")}
            inputProps={{ maxLength: 255 }}
            autoFocus
          />
          <TextField
            size="small"
            label="Description (optional)"
            placeholder="What belongs in this topic, in one sentence"
            value={form.description}
            onChange={set("description")}
            multiline
            minRows={2}
            inputProps={{ maxLength: 2000 }}
          />
          <Box>
            <Stack direction="row" alignItems="center" gap={0.5}>
              <Typography variant="s1" sx={{ fontWeight: 500 }}>
                3 example phrases
              </Typography>
              <InfoTip
                title={`Write them the way users do. Topics uses them to find matching ${units.many}.`}
              />
            </Stack>
            <Stack gap={1} sx={{ mt: 0.75 }}>
              {form.examples.map((value, i) => (
                <TextField
                  key={i}
                  size="small"
                  value={value}
                  placeholder={PLACEHOLDERS[i]}
                  onChange={setExample(i)}
                  inputProps={{
                    maxLength: 200,
                    "aria-label": `Example phrase ${i + 1}`,
                  }}
                />
              ))}
            </Stack>
          </Box>
        </Stack>
        <Box>
          <StepHeading title="Preview" />
          <Preview state={state} units={units} basic={basic} />
        </Box>
      </Stack>
    </CustomizeDrawer>
  );
}

AddTopicDrawer.propTypes = {
  projectId: PropTypes.string.isRequired,
  lens: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string.isRequired,
  }).isRequired,
  units: PropTypes.shape({
    one: PropTypes.string,
    many: PropTypes.string,
  }).isRequired,
  // Whether the project is read without a model.
  basic: PropTypes.bool,
  onAdd: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};

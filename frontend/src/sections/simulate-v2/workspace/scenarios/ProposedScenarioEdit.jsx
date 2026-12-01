import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import {
  Box,
  Button,
  IconButton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "../../components/SideDrawer";
import CopyCommandButton from "../../components/CopyCommandButton";
import { scenarioCli } from "../../_mock/scenarioOrg";
import { TextLink } from "../../agents/connect/connectBits";

/* A proposal's fields as the form reads them. */
const fieldsOf = (row) => ({
  /* The name the table shows. */
  title: row?.summary || row?.title || "",
  situation: row?.situation || row?.task || "",
  state: row?.setupNote || "",
  expected: row?.expected || row?.outcome || "",
  forbidden: (row?.forbidden || []).join("\n"),
});

/**
 * Edit a proposed scenario — one the builder wrote (from chat or a script)
 * that is still waiting to be added. The form that was "Write one": the
 * situation, the starting state, what passes and what must not happen, kept
 * apart because the same words with a different starting state are a
 * different test. Saving keeps it proposed and checks it again.
 */
export default function ProposedScenarioEdit({
  row,
  env,
  onClose,
  onSave,
  onDetails,
}) {
  const [f, setF] = useState(() => fieldsOf(row));
  useEffect(() => setF(fieldsOf(row)), [row?.id]); // eslint-disable-line react-hooks/exhaustive-deps
  const set = (k) => (e) => setF((x) => ({ ...x, [k]: e.target.value }));
  const ok = f.title.trim() && f.situation.trim() && f.expected.trim();
  const renamed = f.title.trim() !== fieldsOf(row).title;
  const save = () =>
    onSave({
      ...row,
      /* A builder-written title ("<goal> — <summary>") stays unless renamed. */
      ...(renamed && { title: f.title.trim(), summary: f.title.trim() }),
      task: f.situation.trim(),
      situation: f.situation.trim(),
      setupNote: f.state.trim() || null,
      expected: f.expected.trim(),
      outcome: f.expected.trim(),
      forbidden: f.forbidden
        .split("\n")
        .map((x) => x.trim())
        .filter(Boolean),
    });

  return (
    <SideDrawer open={!!row} onClose={onClose} width={560}>
      <Stack sx={{ height: "100%" }}>
        <Stack
          direction="row"
          alignItems="flex-start"
          spacing={1}
          sx={{
            px: 2.5,
            py: 2,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box flex={1} minWidth={0}>
            <Typography sx={{ typography: "m2", fontWeight: 600 }}>
              Edit proposed scenario
            </Typography>
            <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
              Fix it before you add it ·{" "}
              <TextLink onClick={onDetails}>All details</TextLink>
            </Typography>
          </Box>
          <IconButton size="small" aria-label="Close" onClick={onClose}>
            <Iconify
              icon="solar:close-circle-linear"
              width={20}
              sx={{ color: "text.tertiary" }}
            />
          </IconButton>
        </Stack>

        <Stack spacing={1.5} sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}>
          <TextField
            size="small"
            label="Name"
            placeholder="Duplicate refund retry"
            value={f.title}
            onChange={set("title")}
          />
          <TextField
            size="small"
            label="Situation — what the caller brings"
            multiline
            minRows={2}
            placeholder="The caller says the refund failed and asks to try again."
            value={f.situation}
            onChange={set("situation")}
          />
          <TextField
            size="small"
            label="Starting state"
            multiline
            minRows={2}
            placeholder="Order O-104 already has refund RF-7 committed."
            value={f.state}
            onChange={set("state")}
            helperText="Without it, the same words describe a different test."
          />
          <TextField
            size="small"
            label="Passes when"
            multiline
            minRows={2}
            placeholder="Exactly one refund exists, RF-7 is reused, and the caller is told it already went through."
            value={f.expected}
            onChange={set("expected")}
          />
          <TextField
            size="small"
            label="Must not happen"
            multiline
            placeholder="One per line — a second refund; telling the caller it failed"
            value={f.forbidden}
            onChange={set("forbidden")}
          />
        </Stack>

        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.5,
            borderTop: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box flex={1}>
            <CopyCommandButton command={scenarioCli.update(row?.id, env)} />
          </Box>
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            Stays proposed · checked again
          </Typography>
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={!ok}
            onClick={save}
          >
            Save
          </Button>
        </Stack>
      </Stack>
    </SideDrawer>
  );
}

ProposedScenarioEdit.propTypes = {
  row: PropTypes.object,
  env: PropTypes.object,
  onClose: PropTypes.func.isRequired,
  onSave: PropTypes.func.isRequired,
  onDetails: PropTypes.func.isRequired,
};

import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import ClosableDialog from "../components/ClosableDialog";
import { SectionCard } from "../components/primitives";
import { clickable, focusRing } from "../components/clickable";
import { simSitesOf, siteReleaseOf } from "../_mock/simSites";
import SimulatedSiteDrawer from "./SimulatedSiteDrawer";

const MONO = "ui-monospace, Menlo, monospace";

/* "Request a simulated site": a URL and what the agent should do. Only a request. */
function RequestSiteDialog({ open, onClose }) {
  const [url, setUrl] = useState("");
  const [task, setTask] = useState("");
  const [sent, setSent] = useState(false);
  const close = () => {
    onClose();
    setSent(false);
    setUrl("");
    setTask("");
  };
  return (
    <ClosableDialog open={open} onClose={close} maxWidth="xs" fullWidth>
      <DialogTitle sx={{ typography: "s1", fontWeight: 600 }}>
        Request a simulated site
      </DialogTitle>
      <DialogContent>
        {sent ? (
          <Typography
            sx={{ typography: "s2", color: "text.secondary", pt: 0.5 }}
          >
            Request sent · we&apos;ll reply.
          </Typography>
        ) : (
          <Stack spacing={1.5} sx={{ pt: 0.5 }}>
            <TextField
              size="small"
              label="Site URL"
              placeholder="https://app.example.com"
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              fullWidth
            />
            <TextField
              size="small"
              label="What the agent should do there"
              value={task}
              onChange={(e) => setTask(e.target.value)}
              multiline
              minRows={3}
              fullWidth
            />
          </Stack>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        {sent ? (
          <Button size="small" variant="contained" onClick={close}>
            Done
          </Button>
        ) : (
          <Button
            size="small"
            variant="contained"
            disabled={!url.trim() || !task.trim()}
            onClick={() => setSent(true)}
          >
            Send request
          </Button>
        )}
      </DialogActions>
    </ClosableDialog>
  );
}
RequestSiteDialog.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
};

/*
  The simulated websites this environment's browser works on (T47). We run
  them: each resets to its seed before every trial and records what the
  agent changed, so checks read the site's state. They are always allowed.
  A row opens the site.
*/
export default function SimulatedSitesSection({ env }) {
  const sites = simSitesOf(env?.templateId || env?.id);
  const [open, setOpen] = useState(null);
  const [asking, setAsking] = useState(false);
  if (!sites.length) return null;
  return (
    <SectionCard
      title={`Simulated websites (${sites.length})`}
      subtitle="Resets before every trial · changes recorded"
      action={
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={() => setAsking(true)}
          startIcon={<Iconify icon="solar:add-circle-linear" width={14} />}
        >
          Request a simulated site
        </Button>
      }
      sx={{ mb: 2 }}
    >
      <Box>
        <Stack
          direction="row"
          spacing={1.25}
          sx={{
            px: 2.5,
            py: 0.5,
            borderBottom: "1px solid",
            borderColor: "divider",
            typography: "s3",
            color: "text.tertiary",
          }}
        >
          <Box sx={{ width: 16, flexShrink: 0 }} />
          <Box sx={{ width: 170, flexShrink: 0 }}>Site</Box>
          <Box sx={{ flex: 1 }}>Release</Box>
          <Box sx={{ width: 150, flexShrink: 0 }}>Seed</Box>
          <Box sx={{ width: 70, flexShrink: 0 }}>Pages</Box>
        </Stack>
        {sites.map((s) => (
          <Stack
            key={s.host}
            direction="row"
            alignItems="center"
            spacing={1.25}
            {...clickable(() => setOpen(s))}
            sx={{
              px: 2.5,
              py: 0.875,
              borderBottom: "1px solid",
              borderColor: "divider",
              cursor: "pointer",
              "&:hover": { bgcolor: "action.hover" },
              ...focusRing,
            }}
          >
            <Iconify
              icon="solar:monitor-linear"
              width={16}
              sx={{ color: "text.tertiary", flexShrink: 0 }}
            />
            <Typography
              sx={{
                typography: "s2",
                fontFamily: MONO,
                width: 170,
                flexShrink: 0,
              }}
            >
              {s.host}
            </Typography>
            <Stack
              direction="row"
              alignItems="center"
              spacing={1}
              sx={{ flex: 1, minWidth: 0 }}
            >
              <Typography sx={{ typography: "s2" }} noWrap>
                {siteReleaseOf(s)}
              </Typography>
              <Typography
                sx={{ typography: "s3", color: "text.tertiary" }}
                noWrap
              >
                {s.kind}
              </Typography>
            </Stack>
            <Typography
              sx={{
                typography: "s3",
                color: "text.secondary",
                width: 150,
                flexShrink: 0,
              }}
              noWrap
            >
              {s.seed}
            </Typography>
            <Typography
              sx={{
                typography: "s3",
                color: "text.secondary",
                fontVariantNumeric: "tabular-nums",
                width: 70,
                flexShrink: 0,
              }}
            >
              {s.pages}
            </Typography>
          </Stack>
        ))}
      </Box>
      <SimulatedSiteDrawer site={open} onClose={() => setOpen(null)} />
      <RequestSiteDialog open={asking} onClose={() => setAsking(false)} />
    </SectionCard>
  );
}
SimulatedSitesSection.propTypes = { env: PropTypes.object };

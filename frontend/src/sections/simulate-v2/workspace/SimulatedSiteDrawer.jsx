import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import {
  Box,
  Button,
  IconButton,
  Stack,
  Tab,
  Tabs,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "../components/SideDrawer";
import BrowserApp, { deriveState } from "../run/stages/BrowserApps";
import { secondsOf, siteReleaseOf } from "../_mock/simSites";

const MONO = "ui-monospace, Menlo, monospace";
const APP_OF_HOST = {
  "app.taskly.dev": "todo",
  "play.2048.io": "game",
  "app.acme-admin.com": "admin",
};

/* Key and value on one line, like the World tables. */
function Row({ k, v, mono }) {
  return (
    <Stack
      direction="row"
      spacing={1.5}
      sx={{ py: 0.75, borderBottom: "1px solid", borderColor: "divider" }}
    >
      <Typography
        sx={{
          typography: "s2",
          color: "text.tertiary",
          width: 140,
          flexShrink: 0,
        }}
      >
        {k}
      </Typography>
      <Typography
        sx={{ typography: "s2", flex: 1, ...(mono && { fontFamily: MONO }) }}
      >
        {v}
      </Typography>
    </Stack>
  );
}
Row.propTypes = {
  k: PropTypes.string,
  v: PropTypes.node,
  mono: PropTypes.bool,
};

function PreviewTab({ site }) {
  const app = APP_OF_HOST[site.host] || "admin";
  const [path, setPath] = useState(site.paths[0]);
  return (
    <Stack spacing={1.25}>
      <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
        Changes discarded
      </Typography>
      <Box
        sx={{
          borderRadius: "8px",
          overflow: "hidden",
          border: "1px solid",
          borderColor: "divider",
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 1.25,
            py: 0.75,
            borderBottom: "1px solid",
            borderColor: "divider",
            bgcolor: "background.neutral",
          }}
        >
          <Iconify
            icon="solar:lock-keyhole-minimalistic-linear"
            width={12}
            sx={{ color: "text.tertiary" }}
          />
          <Typography
            noWrap
            sx={{ typography: "s3", color: "text.tertiary", fontFamily: MONO }}
          >
            {`${site.host}${path}`}
          </Typography>
        </Stack>
        <Box sx={{ position: "relative", height: 300 }}>
          <BrowserApp app={app} state={deriveState(app, [])} focus={null} />
        </Box>
      </Box>
      <Stack direction="row" flexWrap="wrap" sx={{ gap: 0.75 }}>
        {site.paths.map((p) => (
          <Button
            key={p}
            size="small"
            variant="outlined"
            color="inherit"
            onClick={() => setPath(p)}
            sx={{
              fontFamily: MONO,
              typography: "s3",
              borderColor: p === path ? "text.primary" : "divider",
            }}
          >
            {p}
          </Button>
        ))}
      </Stack>
    </Stack>
  );
}
PreviewTab.propTypes = { site: PropTypes.object.isRequired };

function DataTab({ site }) {
  return (
    <Stack spacing={2}>
      <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
        {site.seed}
      </Typography>
      {site.tables.map((t) => (
        <Box key={t.name}>
          <Stack
            direction="row"
            alignItems="baseline"
            spacing={1}
            sx={{ mb: 0.5 }}
          >
            <Typography
              sx={{ typography: "s2", fontWeight: 600, fontFamily: MONO }}
            >
              {t.name}
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {`${t.rows.toLocaleString()} ${t.rows === 1 ? "row" : "rows"}`}
            </Typography>
          </Stack>
          <Box
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
              overflow: "hidden",
            }}
          >
            <Stack
              direction="row"
              sx={{ px: 1.5, py: 0.5, bgcolor: "background.neutral" }}
            >
              {t.columns.map((c) => (
                <Typography
                  key={c}
                  sx={{
                    typography: "s3",
                    color: "text.tertiary",
                    flex: 1,
                    fontFamily: MONO,
                  }}
                >
                  {c}
                </Typography>
              ))}
            </Stack>
            {t.sample.map((r) => (
              <Stack
                key={r.join("|")}
                direction="row"
                sx={{
                  px: 1.5,
                  py: 0.5,
                  borderTop: "1px solid",
                  borderColor: "divider",
                }}
              >
                {r.map((c, i) => (
                  <Typography
                    // eslint-disable-next-line react/no-array-index-key
                    key={i}
                    noWrap
                    sx={{ typography: "s2", flex: 1, minWidth: 0 }}
                  >
                    {c}
                  </Typography>
                ))}
              </Stack>
            ))}
            {t.sample.length === 0 && (
              <Typography
                sx={{
                  typography: "s2",
                  color: "text.tertiary",
                  px: 1.5,
                  py: 0.75,
                }}
              >
                Empty
              </Typography>
            )}
          </Box>
        </Box>
      ))}
    </Stack>
  );
}
DataTab.propTypes = { site: PropTypes.object.isRequired };

function ResetTab({ site }) {
  /* idle -> resetting -> passed */
  const [phase, setPhase] = useState("idle");
  const timer = useRef(null);
  useEffect(() => () => clearTimeout(timer.current), []);
  const resetNow = () => {
    setPhase("resetting");
    timer.current = setTimeout(() => setPhase("passed"), 900);
  };
  return (
    <Stack spacing={2}>
      <Box>
        <Row k="Resets" v="Before every trial" />
        <Row k="Method" v={site.resetMethod} />
        <Row
          k="Last reset"
          v={
            <Stack direction="row" alignItems="center" spacing={1}>
              <Box
                component="span"
                sx={{
                  typography: "s3",
                  px: 0.75,
                  borderRadius: "4px",
                  border: "1px solid",
                  borderColor: "divider",
                  color:
                    phase === "resetting"
                      ? "text.tertiary"
                      : "status.success.fg",
                }}
              >
                {phase === "resetting" ? "Resetting…" : "Passed"}
              </Box>
              <Typography
                component="span"
                sx={{ typography: "s2", color: "text.secondary" }}
              >
                {secondsOf(site.resetMs)}
              </Typography>
            </Stack>
          }
        />
      </Box>
      <Stack direction="row" alignItems="center" spacing={1.5}>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          disabled={phase === "resetting"}
          onClick={resetNow}
          startIcon={<Iconify icon="solar:restart-linear" width={16} />}
        >
          Reset now
        </Button>
      </Stack>
    </Stack>
  );
}
ResetTab.propTypes = { site: PropTypes.object.isRequired };

function VersionsTab({ site }) {
  return (
    <Stack spacing={1.25}>
      <Box
        sx={{ border: "1px solid", borderColor: "divider", borderRadius: 1 }}
      >
        {site.versions.map((v, i) => (
          <Stack
            key={v.release}
            direction="row"
            spacing={1.5}
            sx={{
              px: 1.5,
              py: 1,
              borderTop: i ? "1px solid" : "none",
              borderColor: "divider",
            }}
          >
            <Typography
              sx={{
                typography: "s2",
                fontWeight: 600,
                width: 44,
                flexShrink: 0,
              }}
            >
              {v.release}
            </Typography>
            <Typography
              sx={{ typography: "s2", color: "text.secondary", flex: 1 }}
            >
              {v.note}
            </Typography>
            {v.release === site.release && (
              <Box
                component="span"
                sx={{
                  typography: "s3",
                  px: 0.75,
                  borderRadius: "4px",
                  border: "1px solid",
                  borderColor: "divider",
                  color: "status.success.fg",
                  alignSelf: "center",
                }}
              >
                In use
              </Box>
            )}
            <Typography
              sx={{ typography: "s3", color: "text.tertiary", flexShrink: 0 }}
            >
              {v.date}
            </Typography>
          </Stack>
        ))}
      </Box>
    </Stack>
  );
}
VersionsTab.propTypes = { site: PropTypes.object.isRequired };

const TABS = [
  ["preview", "Preview", PreviewTab],
  ["data", "Data", DataTab],
  ["reset", "Reset", ResetTab],
  ["versions", "Versions", VersionsTab],
];

/*
  One simulated site (T47): what it looks like, the data every trial starts
  with, how and when it resets, and which release this environment is locked
  to. Preview changes are discarded; nothing here touches a trial.
*/
export default function SimulatedSiteDrawer({ site, onClose }) {
  const [tab, setTab] = useState("preview");
  /* Keep the last site while the drawer slides out. */
  const shown = useRef(site);
  if (site) shown.current = site;
  const s = shown.current;
  const Body = TABS.find(([id]) => id === tab)[2];
  return (
    <SideDrawer open={!!site} onClose={onClose} width={560}>
      {s && (
        <Box sx={{ height: "100%", display: "flex", flexDirection: "column" }}>
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{
              px: 2.5,
              py: 1.75,
              borderBottom: 1,
              borderColor: "divider",
              flexShrink: 0,
            }}
          >
            <Box flex={1} minWidth={0}>
              <Typography noWrap sx={{ typography: "m3", fontWeight: 600 }}>
                {siteReleaseOf(s)}
              </Typography>
              <Typography
                noWrap
                sx={{
                  typography: "s3",
                  color: "text.tertiary",
                  fontFamily: MONO,
                }}
              >
                {`${s.host} · ${s.kind}`}
              </Typography>
            </Box>
            <IconButton size="small" onClick={onClose} aria-label="Close">
              <Iconify icon="solar:close-linear" width={20} />
            </IconButton>
          </Stack>
          <Box
            sx={{
              px: 2.5,
              borderBottom: 1,
              borderColor: "divider",
              flexShrink: 0,
            }}
          >
            <Tabs
              sx={{ boxShadow: "none" }}
              value={tab}
              onChange={(_, v) => setTab(v)}
            >
              {TABS.map(([id, label]) => (
                <Tab key={id} value={id} label={label} disableRipple />
              ))}
            </Tabs>
          </Box>
          <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}>
            <Body site={s} />
          </Box>
        </Box>
      )}
    </SideDrawer>
  );
}
SimulatedSiteDrawer.propTypes = {
  site: PropTypes.object,
  onClose: PropTypes.func.isRequired,
};

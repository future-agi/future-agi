import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Chip,
  Divider,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  MAX_BROWSER_SITES,
  isValidPublicSitePattern,
} from "../../buildDrawer/forms/BrowserSurfaceFields";

export default function BrowserSitesCard({
  surface,
  canEdit = true,
  onSaveSites = null,
  onRequestSimulatedSite = null,
}) {
  const [siteInput, setSiteInput] = useState("");
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const [localSites, setLocalSites] = useState(() =>
    Array.isArray(surface?.allowed_sites) ? surface.allowed_sites : [],
  );
  const inFlightRef = useRef(false);

  useEffect(() => {
    if (!inFlightRef.current) {
      setLocalSites(
        Array.isArray(surface?.allowed_sites) ? surface.allowed_sites : [],
      );
    }
  }, [surface?.allowed_sites]);

  if (!surface) return null;

  const allowedSites = localSites;
  const simulatedSites = Array.isArray(surface.simulated_sites)
    ? surface.simulated_sites
    : [];
  const worksBy = surface.works_by === "screen" ? "Screen" : "Page";
  const vp = surface.viewport || { width: 1280, height: 800 };
  const readinessChecks = Array.isArray(surface.readiness_checks)
    ? surface.readiness_checks
    : [];

  const commitSites = async (nextSites, fallbackError) => {
    if (inFlightRef.current) return;
    inFlightRef.current = true;
    setError("");
    setSaving(true);
    try {
      const result = await onSaveSites?.(nextSites);
      const returnedSites = result?.surface?.allowed_sites;
      if (Array.isArray(returnedSites)) {
        setLocalSites(returnedSites);
      } else {
        setLocalSites(nextSites);
      }
      return true;
    } catch (err) {
      setError(err?.message || fallbackError);
      return false;
    } finally {
      inFlightRef.current = false;
      setSaving(false);
    }
  };

  const handleAddSite = async () => {
    if (saving || inFlightRef.current) return;
    const cleaned = siteInput.trim().toLowerCase();
    if (!cleaned) return;
    if (!isValidPublicSitePattern(cleaned)) {
      setError("Enter a public host name like app.example.com (no wildcards or internal hosts)");
      return;
    }
    if (allowedSites.includes(cleaned)) {
      setSiteInput("");
      setError("");
      return;
    }
    if (allowedSites.length >= MAX_BROWSER_SITES) {
      setError(`At most ${MAX_BROWSER_SITES} allowed sites can be configured`);
      return;
    }
    const ok = await commitSites(
      [...allowedSites, cleaned],
      "Could not update allowed sites",
    );
    if (ok) {
      setSiteInput("");
    }
  };

  const handleRemoveSite = async (host) => {
    if (saving || inFlightRef.current) return;
    await commitSites(
      allowedSites.filter((s) => s !== host),
      "Could not remove site",
    );
  };

  return (
    <Box
      data-testid="browser-sites-card"
      sx={{
        mb: 2,
        p: 2,
        borderRadius: 1.5,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        flexWrap="wrap"
        gap={1}
        sx={{ mb: 1.5 }}
      >
        <Stack direction="row" alignItems="center" spacing={1}>
          <Iconify
            icon={
              surface.works_by === "screen"
                ? "solar:monitor-linear"
                : "solar:global-linear"
            }
            width={18}
          />
          <Typography variant="subtitle2">
            {surface.works_by === "screen"
              ? "Desktop & simulated sites"
              : "Browser & simulated sites"}
          </Typography>
        </Stack>
        <Stack direction="row" spacing={0.75} flexWrap="wrap" useFlexGap>
          <Chip
            size="small"
            variant="soft"
            color="info"
            label={`Works by: ${worksBy}`}
          />
          <Chip
            size="small"
            variant="outlined"
            label={`${vp.width} × ${vp.height}`}
          />
          {surface.read_only_writes && (
            <Chip
              size="small"
              variant="soft"
              color="warning"
              label="External writes blocked"
            />
          )}
          {surface.max_parallel_browsers != null && (
            <Chip
              size="small"
              variant="outlined"
              label={`Up to ${surface.max_parallel_browsers} browsers`}
            />
          )}
        </Stack>
      </Stack>

      {/* Simulated websites */}
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        sx={{ mb: 1 }}
      >
        <Typography variant="caption" color="text.secondary" fontWeight={600}>
          SIMULATED WEBSITES ({simulatedSites.length})
        </Typography>
        {canEdit && onRequestSimulatedSite && (
          <Button
            size="small"
            variant="text"
            startIcon={<Iconify icon="solar:add-circle-linear" width={15} />}
            onClick={onRequestSimulatedSite}
          >
            Request a simulated site
          </Button>
        )}
      </Stack>

      {simulatedSites.length > 0 ? (
        <Stack spacing={1} sx={{ mb: 2 }}>
          {simulatedSites.map((site) => {
            const metaParts = [
              site.host,
              site.seed || null,
              site.pages != null
                ? `${site.pages} ${site.pages === 1 ? "page" : "pages"}`
                : null,
            ].filter(Boolean);
            const resetVerified = site.reset_verified === true;
            return (
              <Stack
                key={site.host}
                direction="row"
                alignItems="center"
                justifyContent="space-between"
                sx={{
                  px: 1.5,
                  py: 1,
                  borderRadius: 1,
                  border: "1px solid",
                  borderColor: "divider",
                  bgcolor: "background.neutral",
                }}
              >
                <Stack spacing={0.25}>
                  <Typography variant="body2" fontWeight={600}>
                    {site.name || site.host}
                  </Typography>
                  <Typography
                    variant="caption"
                    color="text.secondary"
                    sx={{ fontFamily: "monospace" }}
                  >
                    {metaParts.join(" · ")}
                  </Typography>
                </Stack>
                <Chip
                  size="small"
                  color={resetVerified ? "success" : "default"}
                  variant={resetVerified ? "soft" : "outlined"}
                  label={
                    site.reset_seconds
                      ? resetVerified
                        ? `Reset ✓ ${site.reset_seconds}s`
                        : `Reset ~${site.reset_seconds}s`
                      : "Reset per trial"
                  }
                />
              </Stack>
            );
          })}
        </Stack>
      ) : (
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{ display: "block", mb: 2 }}
        >
          No simulated websites configured yet — external allowlisted sites will
          be used with fail-closed egress controls.
        </Typography>
      )}

      <Divider sx={{ my: 1.5 }} />

      {/* Allowed sites */}
      <Typography
        variant="caption"
        color="text.secondary"
        fontWeight={600}
        sx={{ display: "block", mb: 1 }}
      >
        ALLOWED SITES ({allowedSites.length})
      </Typography>
      <Stack
        direction="row"
        spacing={0.75}
        flexWrap="wrap"
        useFlexGap
        sx={{ mb: 1.25 }}
      >
        {allowedSites.length === 0 ? (
          <Typography variant="caption" color="text.disabled">
            Only local simulated sites are reachable (strict zero-egress).
          </Typography>
        ) : (
          allowedSites.map((site) => (
            <Chip
              key={site}
              size="small"
              label={site}
              sx={{ fontFamily: "monospace" }}
              onDelete={
                canEdit && onSaveSites && !saving
                  ? () => handleRemoveSite(site)
                  : undefined
              }
            />
          ))
        )}
      </Stack>

      {canEdit && onSaveSites && (
        <Stack direction="row" spacing={1} alignItems="center">
          <TextField
            size="small"
            fullWidth
            placeholder="app.example.com"
            value={siteInput}
            onChange={(e) => setSiteInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                handleAddSite();
              }
            }}
            disabled={saving}
            inputProps={{ "data-testid": "allow-site-input" }}
          />
          <Button
            size="small"
            variant="outlined"
            disabled={saving || !siteInput.trim()}
            onClick={handleAddSite}
            data-testid="allow-site-button"
            sx={{ whiteSpace: "nowrap" }}
          >
            + Allow site
          </Button>
        </Stack>
      )}

      {error && (
        <Alert severity="error" sx={{ mt: 1, py: 0.25 }}>
          {error}
        </Alert>
      )}

      {readinessChecks.length > 0 && (
        <>
          <Divider sx={{ my: 1.5 }} />

          {/* Surface readiness checks (only real backend-reported checks) */}
          <Box data-testid="browser-rl-readiness-strip">
            <Typography
              variant="caption"
              color="text.secondary"
              fontWeight={600}
              sx={{ display: "block", mb: 1 }}
            >
              Surface readiness checks
            </Typography>
            <Stack direction="row" spacing={0.75} flexWrap="wrap" useFlexGap>
              {readinessChecks.map((check) => {
                const status = String(check?.status || "pending").toLowerCase();
                const isVerified = status === "verified";
                const isConfigured = status === "configured";
                const color = isVerified
                  ? check.passed === false
                    ? "error"
                    : "success"
                  : isConfigured
                    ? check.passed === false
                      ? "warning"
                      : "info"
                    : "default";
                const statusLabel = isVerified
                  ? check.passed === false
                    ? "failed"
                    : "verified"
                  : isConfigured
                    ? check.passed === false
                      ? "not configured"
                      : "configured"
                    : "pending";
                return (
                  <Chip
                    key={check.id || check.label}
                    size="small"
                    variant={isVerified ? "soft" : "outlined"}
                    color={color}
                    data-testid={`readiness-check-${check.id || check.label}`}
                    label={`${check.label} · ${statusLabel}`}
                  />
                );
              })}
            </Stack>
          </Box>
        </>
      )}
    </Box>
  );
}

BrowserSitesCard.propTypes = {
  surface: PropTypes.shape({
    kind: PropTypes.string,
    works_by: PropTypes.string,
    viewport: PropTypes.shape({
      width: PropTypes.number,
      height: PropTypes.number,
    }),
    allowed_sites: PropTypes.arrayOf(PropTypes.string),
    simulated_sites: PropTypes.arrayOf(PropTypes.object),
    read_only_writes: PropTypes.bool,
    max_parallel_browsers: PropTypes.number,
    readiness_checks: PropTypes.arrayOf(
      PropTypes.shape({
        id: PropTypes.string,
        label: PropTypes.string,
        passed: PropTypes.bool,
        status: PropTypes.string,
      }),
    ),
  }),
  canEdit: PropTypes.bool,
  onSaveSites: PropTypes.func,
  onRequestSimulatedSite: PropTypes.func,
};

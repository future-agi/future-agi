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

const CERT_CHECK_LABELS = {
  reset_idempotency: "Reset idempotency",
  zero_action_baseline: "Zero-action baseline",
  reference_rollout: "Reference rollout",
  cheat_spoof_probe: "Anti-cheat probe",
  clone_integrity: "Clone integrity",
};

const REMOTE_BROWSER_PROVIDER_LABELS = {
  browserbase: "Browserbase",
  steel: "Steel",
  kernel: "Kernel",
  hyperbrowser: "Hyperbrowser",
  anchor: "Anchor",
  browserless: "Browserless",
  e2b: "E2B",
};

const URL_GYM_TRACK_LABELS = {
  replay: "Replay (pixel-identical)",
  hybrid: "Hybrid (replay + live writes)",
  clone: "Full-stack clone",
};

function formatProviderLabel(provider) {
  const raw = String(provider || "").trim();
  if (!raw) return "";
  return REMOTE_BROWSER_PROVIDER_LABELS[raw.toLowerCase()] || raw;
}

function formatCaptureDate(urlGym) {
  if (!urlGym) return null;
  if (typeof urlGym.capture_date === "string" && urlGym.capture_date.trim()) {
    const trimmed = urlGym.capture_date.trim();
    const isoMatch = trimmed.match(/^(\d{4}-\d{2}-\d{2})/);
    if (isoMatch) return isoMatch[1];
    const parsed = new Date(trimmed);
    if (!Number.isNaN(parsed.getTime())) {
      return parsed.toISOString().slice(0, 10);
    }
    return trimmed;
  }
  if (
    typeof urlGym.capture_epoch_ms === "number" &&
    Number.isFinite(urlGym.capture_epoch_ms)
  ) {
    const parsed = new Date(urlGym.capture_epoch_ms);
    if (!Number.isNaN(parsed.getTime())) {
      return parsed.toISOString().slice(0, 10);
    }
  }
  return null;
}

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
  const cuaCertification =
    surface.cua_certification &&
    Array.isArray(surface.cua_certification.checks) &&
    surface.cua_certification.checks.length > 0
      ? surface.cua_certification
      : null;
  const proceduralCoverage =
    surface.procedural_coverage &&
    typeof surface.procedural_coverage.total_variants === "number"
      ? surface.procedural_coverage
      : null;
  const isLiveSiteBlocked =
    surface.live_sites === true || surface.rl_blocked_reason === "live_site";
  const isLiveWeb = isLiveSiteBlocked || Boolean(surface.remote_browser);
  const providerLabel = formatProviderLabel(surface.remote_browser?.provider);
  const urlGym =
    surface.url_gym && typeof surface.url_gym === "object"
      ? surface.url_gym
      : null;
  const urlGymTrackLabel = urlGym?.track
    ? URL_GYM_TRACK_LABELS[urlGym.track] || urlGym.track
    : null;
  const urlGymCaptureDate = formatCaptureDate(urlGym);
  const urlGymOriginsCount = Array.isArray(urlGym?.origins)
    ? urlGym.origins.length
    : typeof urlGym?.origins === "number" && Number.isFinite(urlGym.origins)
      ? urlGym.origins
      : null;
  const hasUrlGymMissRate =
    typeof urlGym?.miss_rate === "number" && Number.isFinite(urlGym.miss_rate);
  const hasUrlGymStructuralScore =
    typeof urlGym?.structural_score === "number" &&
    Number.isFinite(urlGym.structural_score);
  const hasUrlGymProvenance = Boolean(
    urlGym &&
      (urlGymTrackLabel ||
        urlGymCaptureDate ||
        urlGymOriginsCount !== null ||
        hasUrlGymMissRate ||
        hasUrlGymStructuralScore),
  );
  const isCertFailedBlocked =
    !isLiveWeb &&
    (surface.cua_certification?.certified === false ||
      surface.rl_blocked_reason === "cua_certification_failed");
  const rlBlockedMessage = isLiveWeb
    ? "Evals only. RL serving is blocked because this environment uses a live site. Live site — results are not reproducible."
    : isCertFailedBlocked
      ? "Evals only. RL serving is blocked because certification failed."
      : null;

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
            width={16}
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
          {isLiveWeb && (
            <Chip
              size="small"
              variant="soft"
              color="warning"
              data-testid="live-web-eval-only-chip"
              label="Live Web (Eval-Only)"
            />
          )}
          {isLiveWeb && providerLabel && (
            <Chip
              size="small"
              variant="outlined"
              data-testid="live-web-provider-chip"
              label={`Provider: ${providerLabel}`}
            />
          )}
          {isLiveWeb && surface.egress_policy && (
            <Chip
              size="small"
              variant="outlined"
              data-testid="live-web-egress-policy-chip"
              label={`Egress: ${surface.egress_policy}`}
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

      {hasUrlGymProvenance && (
        <Stack
          direction="row"
          spacing={0.75}
          flexWrap="wrap"
          useFlexGap
          data-testid="url-gym-provenance-strip"
          sx={{ mb: 1.5 }}
        >
          {urlGymTrackLabel && (
            <Chip
              size="small"
              variant="soft"
              color="primary"
              data-testid="url-gym-track-chip"
              label={urlGymTrackLabel}
            />
          )}
          {urlGymCaptureDate && (
            <Chip
              size="small"
              variant="outlined"
              data-testid="url-gym-captured-chip"
              label={`Captured ${urlGymCaptureDate}`}
            />
          )}
          {urlGymOriginsCount !== null && (
            <Chip
              size="small"
              variant="outlined"
              data-testid="url-gym-origins-chip"
              label={`${urlGymOriginsCount} ${urlGymOriginsCount === 1 ? "origin" : "origins"}`}
            />
          )}
          {hasUrlGymMissRate && (
            <Chip
              size="small"
              variant="outlined"
              data-testid="url-gym-miss-rate-chip"
              label={`Miss rate: ${(urlGym.miss_rate * 100).toFixed(1)}%`}
            />
          )}
          {hasUrlGymStructuralScore && (
            <Chip
              size="small"
              variant="outlined"
              data-testid="url-gym-structural-score-chip"
              label={`Fidelity: ${Math.round(urlGym.structural_score * 100)}%`}
            />
          )}
        </Stack>
      )}

      {/* RL-blocked warning banner (D2 live site / D3 certification failure) */}
      {rlBlockedMessage && (
        <Alert
          severity="warning"
          data-testid="cua-rl-blocked-banner"
          sx={{ mb: 1.5 }}
        >
          {rlBlockedMessage}
        </Alert>
      )}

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
            variant="outlined"
            startIcon={<Iconify icon="solar:add-circle-linear" width={14} />}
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

      {cuaCertification && !isLiveWeb && (
        <>
          <Divider sx={{ my: 1.5 }} />
          <Box data-testid="cua-rl-certification-gate">
            <Stack
              direction="row"
              alignItems="center"
              justifyContent="space-between"
              sx={{ mb: 1 }}
            >
              <Typography
                variant="caption"
                color="text.secondary"
                fontWeight={600}
              >
                RL certification gate ({cuaCertification.passed_count}/
                {cuaCertification.total_checks})
              </Typography>
              <Chip
                size="small"
                variant="soft"
                color={cuaCertification.certified ? "success" : "error"}
                label={cuaCertification.certified ? "Certified for RL" : "Certification failed"}
              />
            </Stack>
            <Stack direction="row" spacing={0.75} flexWrap="wrap" useFlexGap>
              {cuaCertification.checks.map((chk) => {
                const title = CERT_CHECK_LABELS[chk.name] || chk.name;
                const status = chk.passed
                  ? "passed"
                  : chk.status === "not_run"
                    ? "not run"
                    : "failed";
                return (
                  <Chip
                    key={chk.name}
                    size="small"
                    variant={chk.passed ? "soft" : "outlined"}
                    color={chk.passed ? "success" : chk.status === "not_run" ? "default" : "error"}
                    data-testid={`cua-cert-check-${chk.name}`}
                    label={`${title} · ${status}`}
                  />
                );
              })}
            </Stack>
          </Box>
        </>
      )}

      {proceduralCoverage && (
        <>
          <Divider sx={{ my: 1.5 }} />
          <Box data-testid="cua-procedural-coverage">
            <Typography
              variant="caption"
              color="text.secondary"
              fontWeight={600}
              sx={{ display: "block", mb: 1 }}
            >
              Procedural task pool (pass@{proceduralCoverage.k} filtered)
            </Typography>
            <Stack direction="row" spacing={0.75} flexWrap="wrap" useFlexGap>
              <Chip
                size="small"
                variant="soft"
                color="primary"
                label={`${proceduralCoverage.total_variants} generated variants`}
              />
              <Chip
                size="small"
                variant="soft"
                color="success"
                label={`${proceduralCoverage.kept_count} kept for RL`}
              />
              {proceduralCoverage.dropped_impossible_count > 0 && (
                <Chip
                  size="small"
                  variant="outlined"
                  label={`${proceduralCoverage.dropped_impossible_count} impossible dropped`}
                />
              )}
              {proceduralCoverage.dropped_too_hard_count > 0 && (
                <Chip
                  size="small"
                  variant="outlined"
                  label={`${proceduralCoverage.dropped_too_hard_count} too hard dropped`}
                />
              )}
              {proceduralCoverage.dropped_trivial_count > 0 && (
                <Chip
                  size="small"
                  variant="outlined"
                  label={`${proceduralCoverage.dropped_trivial_count} trivial dropped`}
                />
              )}
            </Stack>
          </Box>
        </>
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
    live_sites: PropTypes.bool,
    rl_blocked_reason: PropTypes.string,
    remote_browser: PropTypes.shape({
      provider: PropTypes.string,
      session_id: PropTypes.string,
      replay_ref: PropTypes.string,
      viewer_url: PropTypes.string,
      region: PropTypes.string,
    }),
    egress_policy: PropTypes.string,
    url_gym: PropTypes.shape({
      track: PropTypes.string,
      target_host: PropTypes.string,
      capture_date: PropTypes.string,
      capture_epoch_ms: PropTypes.number,
      origins: PropTypes.oneOfType([
        PropTypes.number,
        PropTypes.arrayOf(PropTypes.string),
      ]),
      miss_rate: PropTypes.number,
      structural_score: PropTypes.number,
    }),
    read_only_writes: PropTypes.bool,
    max_parallel_browsers: PropTypes.number,
    cua_certification: PropTypes.shape({
      schema_version: PropTypes.string,
      certified: PropTypes.bool,
      passed_count: PropTypes.number,
      total_checks: PropTypes.number,
      checks: PropTypes.arrayOf(
        PropTypes.shape({
          name: PropTypes.string,
          status: PropTypes.string,
          passed: PropTypes.bool,
          duration_ms: PropTypes.number,
          detail: PropTypes.string,
        }),
      ),
    }),
    procedural_coverage: PropTypes.shape({
      schema_version: PropTypes.string,
      total_variants: PropTypes.number,
      kept_count: PropTypes.number,
      dropped_impossible_count: PropTypes.number,
      dropped_too_hard_count: PropTypes.number,
      dropped_trivial_count: PropTypes.number,
      dropped_ungraded_count: PropTypes.number,
      k: PropTypes.number,
      splits: PropTypes.object,
    }),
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

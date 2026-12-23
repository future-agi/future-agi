import PropTypes from "prop-types";
import { useRef, useState } from "react";
import {
  Alert,
  Button,
  Chip,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import {
  MAX_BROWSER_SITES,
  isValidPublicSitePattern,
} from "../../buildDrawer/forms/BrowserSurfaceFields";

export default function AllowedSites({
  serverSites = null,
  canEdit = true,
  onSaveSites = null,
}) {
  const [siteInput, setSiteInput] = useState("");
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  // What a save answered, shown until the environment is read again.
  const [saved, setSaved] = useState(null);
  const inFlightRef = useRef(false);
  const current =
    saved && saved.over === serverSites ? saved.sites : serverSites;
  const allowedSites = Array.isArray(current) ? current : [];

  const commitSites = async (nextSites, fallbackError) => {
    if (inFlightRef.current) return;
    inFlightRef.current = true;
    setError("");
    setSaving(true);
    try {
      const result = await onSaveSites?.(nextSites);
      const returnedSites = result?.surface?.allowed_sites;
      setSaved({
        over: serverSites,
        sites: Array.isArray(returnedSites) ? returnedSites : nextSites,
      });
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
      setError(
        "Enter a public host name like app.example.com (no wildcards or internal hosts)",
      );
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
    <>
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
    </>
  );
}

AllowedSites.propTypes = {
  serverSites: PropTypes.arrayOf(PropTypes.string),
  canEdit: PropTypes.bool,
  onSaveSites: PropTypes.func,
};

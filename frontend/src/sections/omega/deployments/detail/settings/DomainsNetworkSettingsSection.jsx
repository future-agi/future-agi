import React, { useEffect, useReducer, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import FormControlLabel from "@mui/material/FormControlLabel";
import MenuItem from "@mui/material/MenuItem";
import Switch from "@mui/material/Switch";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { useDeploymentsApi } from "../../api/DeploymentsApiContext";
import { newIdempotencyKey } from "../../api/idempotency";
import {
  CopyableValue,
  DangerButton,
  FeedbackBanners,
  MONO_FONT,
  RoleReadOnlyNotice,
  SettingsCard,
  Unread,
  errorText,
  isFeatureUnavailable,
  metadataVersionOf,
} from "./SettingsPrimitives";

function CustomDomainsCard({ deployment, canManage }) {
  const api = useDeploymentsApi();
  // Undefined while they are being read; null when they could not be read.
  const [domains, setDomains] = useState(undefined);
  const [hostname, setHostname] = useState("");
  const [unavailable, setUnavailable] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const load = async () => {
    if (typeof api?.listDomains !== "function") return;
    setError("");
    try {
      const rows = await api.listDomains(deployment.id);
      setDomains(Array.isArray(rows) ? rows : []);
      setUnavailable(false);
    } catch (err) {
      if (!domains && isFeatureUnavailable(err)) {
        setUnavailable(true);
      } else {
        setError(errorText(err, "Failed to load custom domains."));
      }
      setDomains((before) => before ?? null);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [api, deployment.id]);

  const handleAdd = async () => {
    if (typeof api?.addDomain !== "function") return;
    const cleaned = hostname.trim().toLowerCase();
    if (!cleaned || !cleaned.includes(".")) {
      setError("Enter a valid hostname such as agent.example.com.");
      return;
    }
    setPending(true);
    setError("");
    setNotice("");
    try {
      await api.addDomain(
        deployment.id,
        { hostname: cleaned },
        { idempotencyKey: newIdempotencyKey("domain-add") },
      );
      setHostname("");
      setNotice(`Added ${cleaned}. Complete DNS TXT verification to attach it.`);
      await load();
    } catch (err) {
      setError(errorText(err, "Failed to add custom domain."));
    } finally {
      setPending(false);
    }
  };

  const handleVerify = async (host) => {
    if (typeof api?.verifyDomain !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    try {
      await api.verifyDomain(deployment.id, host);
      setNotice(`Verified ${host}.`);
      await load();
    } catch (err) {
      setError(errorText(err, `DNS verification for ${host} did not succeed yet.`));
    } finally {
      setPending(false);
    }
  };

  const handleRemove = async (host) => {
    if (typeof api?.removeDomain !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    try {
      await api.removeDomain(deployment.id, host);
      setNotice(`Removed ${host}.`);
      await load();
    } catch (err) {
      setError(errorText(err, `Failed to remove ${host}.`));
    } finally {
      setPending(false);
    }
  };

  return (
    <SettingsCard
      title="Custom domains"
      description="Route your own HTTPS hostname to this deployment after verifying DNS ownership."
      testId="settings-domains"
    >
      {deployment.maintenance?.enabled ? (
        <Alert severity="warning" variant="outlined">
          Maintenance mode is active; custom domains return 503 until maintenance is turned off.
        </Alert>
      ) : null}
      {unavailable ? (
        <Typography typography="s2" color="text.secondary">
          Custom domains are not enabled for this workspace.
        </Typography>
      ) : !domains ? (
        <Unread error={error} />
      ) : (
        <>
          {domains.length === 0 ? (
            <Typography typography="s2" color="text.secondary">
              No custom domains attached.
            </Typography>
          ) : (
            <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
              {domains.map((dom) => (
                <Box
                  key={dom.hostname}
                  data-testid={`domain-row-${dom.hostname}`}
                  sx={{
                    p: 1.25,
                    border: "1px solid",
                    borderColor: "divider",
                    borderRadius: 1,
                    display: "flex",
                    flexDirection: "column",
                    gap: 1,
                  }}
                >
                  <Box
                    sx={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      gap: 1,
                      flexWrap: "wrap",
                    }}
                  >
                    <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
                      <Typography typography="s2" sx={{ fontFamily: MONO_FONT, fontWeight: 600 }}>
                        {dom.hostname}
                      </Typography>
                      <Chip
                        size="small"
                        variant="outlined"
                        color={dom.state === "attached" ? "success" : "warning"}
                        label={dom.state}
                      />
                      <Chip
                        size="small"
                        variant="outlined"
                        label={`TLS: ${dom.certificate || "none"}`}
                      />
                    </Box>
                    {canManage ? (
                      <Box sx={{ display: "flex", gap: 1 }}>
                        {dom.state === "pending" ? (
                          <Button
                            size="small"
                            variant="outlined"
                            color="primary"
                            disabled={pending}
                            onClick={() => handleVerify(dom.hostname)}
                            data-testid={`domain-verify-${dom.hostname}`}
                          >
                            Verify DNS
                          </Button>
                        ) : null}
                        <DangerButton
                          title={`Remove ${dom.hostname}?`}
                          description={
                            dom.state === "attached"
                              ? `Calls to this address no longer reach ${deployment.name}. To use it again, add and verify it once more.`
                              : `This address is not verified yet, so no calls reach ${deployment.name} through it. To use it later, add it again and verify it.`
                          }
                          disabled={pending}
                          onConfirm={() => handleRemove(dom.hostname)}
                          testId={`domain-remove-${dom.hostname}`}
                        >
                          Remove
                        </DangerButton>
                      </Box>
                    ) : null}
                  </Box>
                  {dom.verification ? (
                    <CopyableValue
                      label={`DNS TXT record: ${dom.verification.name}`}
                      value={dom.verification.value}
                      testId={`domain-txt-${dom.hostname}`}
                    />
                  ) : null}
                </Box>
              ))}
            </Box>
          )}

          {canManage ? (
            <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap", alignItems: "center" }}>
              <TextField
                size="small"
                label="Hostname"
                placeholder="agent.example.com"
                value={hostname}
                onChange={(e) => setHostname(e.target.value)}
                disabled={pending}
                inputProps={{ "data-testid": "domain-hostname-input" }}
              />
              <Button
                size="small"
                variant="contained"
                disabled={pending}
                onClick={handleAdd}
                data-testid="domain-add-btn"
              >
                {pending ? "Adding…" : "Add domain"}
              </Button>
            </Box>
          ) : null}
        </>
      )}
      <FeedbackBanners
        error={error}
        notice={notice}
        onRefresh={domains ? undefined : load}
        testIdPrefix="domains"
      />
    </SettingsCard>
  );
}

CustomDomainsCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
};

function AllowedOriginsCard({ deployment, canManage }) {
  const api = useDeploymentsApi();
  const [view, setView] = useState(null);
  const [tries, readAgain] = useReducer((n) => n + 1, 0);
  const [originsText, setOriginsText] = useState("");
  const [unavailable, setUnavailable] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    let cancelled = false;
    if (typeof api?.getAllowedOrigins !== "function") return undefined;
    setError("");
    api
      .getAllowedOrigins(deployment.id)
      .then((res) => {
        if (cancelled) return;
        setView(res ?? {});
        setOriginsText((res?.origins || []).join("\n"));
      })
      .catch((err) => {
        if (cancelled) return;
        if (isFeatureUnavailable(err)) setUnavailable(true);
        else setError(errorText(err, "Failed to load allowed origins."));
      });
    return () => {
      cancelled = true;
    };
  }, [api, deployment.id, tries]);

  const handleSave = async () => {
    if (typeof api?.updateAllowedOrigins !== "function") return;
    const origins = originsText
      .split(/\r?\n/u)
      .map((line) => line.trim())
      .filter(Boolean);
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const updated = await api.updateAllowedOrigins(
        deployment.id,
        {
          expectedVersion: view?.version ?? 0,
          origins,
        },
        { idempotencyKey: newIdempotencyKey("origins") },
      );
      setView(updated);
      setOriginsText((updated?.origins || origins).join("\n"));
      setNotice("Allowed browser origins saved (applies from the next revision).");
    } catch (err) {
      setError(errorText(err, "Failed to save allowed origins."));
    } finally {
      setSaving(false);
    }
  };

  return (
    <SettingsCard
      title="Allowed origins (CORS)"
      description="Browser origins permitted to call this deployment directly (one origin per line, up to 20)."
      testId="settings-allowed-origins"
    >
      {unavailable ? (
        <Typography typography="s2" color="text.secondary">
          Allowed origins configuration is not available on this server.
        </Typography>
      ) : !view ? (
        <Unread error={error} />
      ) : (
        <>
          <TextField
            size="small"
            multiline
            minRows={3}
            label="Allowed origins"
            placeholder="https://app.example.com"
            value={originsText}
            onChange={(e) => setOriginsText(e.target.value)}
            disabled={!canManage || saving}
            inputProps={{
              "data-testid": "allowed-origins-input",
              style: { fontFamily: MONO_FONT },
            }}
          />
          <Box>
            <Button
              size="small"
              variant="contained"
              disabled={!canManage || saving}
              onClick={handleSave}
              data-testid="allowed-origins-save"
            >
              {saving ? "Saving…" : "Save allowed origins"}
            </Button>
          </Box>
        </>
      )}
      <FeedbackBanners
        error={error}
        notice={notice}
        onRefresh={view ? undefined : readAgain}
        testIdPrefix="allowed-origins"
      />
    </SettingsCard>
  );
}

AllowedOriginsCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
};

const FROM_NEXT_START = "Holds from the next restart or new version.";
const NOBODY_CHECKS_CALLERS =
  "This server has no public domain, so nothing checks who calls: a list has no effect here.";

function PrivateNetworkAndRestrictionsCard({ deployment, canManage }) {
  const api = useDeploymentsApi();
  // Null until read; false where the server has none of it.
  const [privateNet, setPrivateNet] = useState(null);
  const [restrictions, setRestrictions] = useState(null);
  const [tries, readAgain] = useReducer((n) => n + 1, 0);
  const [outboundCidrs, setOutboundCidrs] = useState([]);
  const [callersChecked, setCallersChecked] = useState(true);
  const [inboundText, setInboundText] = useState("");
  const [outboundMode, setOutboundMode] = useState("unrestricted");
  const [outboundHostsText, setOutboundHostsText] = useState("");
  const [privateEnabled, setPrivateEnabled] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    let cancelled = false;
    if (typeof api?.getPrivateNetwork === "function") {
      api
        .getPrivateNetwork(deployment.id)
        .then((res) => {
          if (!cancelled) setPrivateNet(res);
        })
        .catch((err) => {
          if (!cancelled && isFeatureUnavailable(err)) setPrivateNet(false);
        });
    }
    if (typeof api?.getNetworkRestrictions === "function") {
      setError("");
      api
        .getNetworkRestrictions(deployment.id)
        .then((res) => {
          if (cancelled) return;
          const nr = res?.networkRestrictions || res || {};
          setRestrictions(nr);
          setInboundText((nr?.inboundAllowlist || []).join("\n"));
          setOutboundMode(nr?.outboundMode || "unrestricted");
          setOutboundHostsText((nr?.outboundHosts || []).join("\n"));
          setPrivateEnabled(nr?.privateNetworkEnabled !== false);
          setCallersChecked(!res?.notApplied?.includes("inboundAllowlist"));
          setOutboundCidrs(res?.outboundAddresses?.addresses ?? []);
        })
        .catch((err) => {
          if (cancelled) return;
          if (isFeatureUnavailable(err)) setRestrictions({});
          else setError(errorText(err, "Failed to load the network settings."));
        });
    }
    return () => {
      cancelled = true;
    };
  }, [api, deployment.id, tries]);

  const handleSave = async () => {
    if (typeof api?.updateNetworkRestrictions !== "function") return;
    const inboundAllowlist = inboundText
      .split(/\r?\n/u)
      .map((s) => s.trim())
      .filter(Boolean);
    const outboundHosts =
      outboundMode === "allowlist"
        ? outboundHostsText
            .split(/\r?\n/u)
            .map((s) => s.trim())
            .filter(Boolean)
        : [];
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const res = await api.updateNetworkRestrictions(
        deployment.id,
        {
          expectedVersion: restrictions?.version ?? 0,
          inboundAllowlist,
          outboundMode,
          outboundHosts,
          privateNetworkEnabled: privateEnabled,
        },
        { idempotencyKey: newIdempotencyKey("net-restrict") },
      );
      const saved = res?.networkRestrictions || res;
      const forTheStart = ["outboundMode", "outboundHosts", "privateNetworkEnabled"];
      const waits = forTheStart.some(
        (name) =>
          JSON.stringify(saved?.[name]) !== JSON.stringify(restrictions?.[name]),
      );
      setRestrictions(saved);
      setNotice(
        waits
          ? "Network restrictions saved. The outbound rules and the private address hold from the next restart or new version."
          : "Network restrictions saved.",
      );
    } catch (err) {
      setError(errorText(err, "Failed to save network restrictions."));
    } finally {
      setSaving(false);
    }
  };

  return (
    <SettingsCard
      title="Private network & network restrictions"
      description="Control workspace-internal reachability, inbound CIDR allowlists, and outbound host egress rules."
      testId="settings-network-restrictions"
    >
      {privateNet?.attached && privateNet?.address ? (
        <CopyableValue
          label="Workspace private address"
          value={privateNet.address}
          testId="private-network-address"
        />
      ) : privateNet === null ? null : (
        <Typography typography="s2" color="text.secondary">
          Workspace private address:{" "}
          {privateNet ? "Not attached to a live replica yet." : "Not configured."}
        </Typography>
      )}
      {outboundCidrs.length > 0 ? (
        <Typography typography="s3" color="text.secondary" sx={{ fontFamily: MONO_FONT }}>
          Static egress CIDRs: {outboundCidrs.join(", ")}
        </Typography>
      ) : null}
      {!restrictions ? (
        <Unread error={error} />
      ) : (
        <>
          <FormControlLabel
            control={
              <Switch
                checked={privateEnabled}
                disabled={!canManage || saving}
                onChange={(e) => setPrivateEnabled(e.target.checked)}
                inputProps={{ "data-testid": "network-private-toggle" }}
              />
            }
            label="Enable workspace private network address"
          />
          <Typography typography="s3" color="text.secondary">
            {FROM_NEXT_START}
          </Typography>
          <TextField
            size="small"
            multiline
            minRows={2}
            label="Inbound CIDR allowlist (one CIDR per line, empty = open)"
            placeholder="203.0.113.0/24"
            value={inboundText}
            onChange={(e) => setInboundText(e.target.value)}
            disabled={
              !canManage || saving || (!callersChecked && inboundText === "")
            }
            helperText={callersChecked ? "Holds at once." : NOBODY_CHECKS_CALLERS}
            inputProps={{
              "data-testid": "network-inbound-cidrs",
              style: { fontFamily: MONO_FONT },
            }}
          />
          <TextField
            select
            size="small"
            label="Outbound egress mode"
            value={outboundMode}
            onChange={(e) => setOutboundMode(e.target.value)}
            disabled={!canManage || saving}
            helperText={FROM_NEXT_START}
            inputProps={{ "data-testid": "network-outbound-mode" }}
          >
            <MenuItem value="unrestricted">Unrestricted</MenuItem>
            <MenuItem value="allowlist">Allowlist specific hosts</MenuItem>
          </TextField>
          {outboundMode === "allowlist" ? (
            <TextField
              size="small"
              multiline
              minRows={2}
              label="Allowed outbound hosts (one host per line)"
              placeholder="api.openai.com"
              value={outboundHostsText}
              onChange={(e) => setOutboundHostsText(e.target.value)}
              disabled={!canManage || saving}
              inputProps={{
                "data-testid": "network-outbound-hosts",
                style: { fontFamily: MONO_FONT },
              }}
            />
          ) : null}
          <Box>
            <Button
              size="small"
              variant="contained"
              disabled={!canManage || saving}
              onClick={handleSave}
              data-testid="network-restrictions-save"
            >
              {saving ? "Saving…" : "Save network restrictions"}
            </Button>
          </Box>
        </>
      )}
      <FeedbackBanners
        error={error}
        notice={notice}
        onRefresh={restrictions ? undefined : readAgain}
        testIdPrefix="network-restrictions"
      />
    </SettingsCard>
  );
}

PrivateNetworkAndRestrictionsCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
};

function RateLimitCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  const existing = deployment.rateLimit || null;
  const [enabled, setEnabled] = useState(Boolean(existing));
  const [rpm, setRpm] = useState(String(existing?.requestsPerMinute ?? 600));
  const [burst, setBurst] = useState(String(existing?.burst ?? 60));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    const cur = deployment.rateLimit || null;
    setEnabled(Boolean(cur));
    if (cur) {
      setRpm(String(cur.requestsPerMinute));
      setBurst(String(cur.burst));
    }
  }, [deployment.id, deployment.rateLimit]);

  const handleSave = async () => {
    if (typeof api?.updateRateLimit !== "function") return;
    let rateLimit = null;
    if (enabled) {
      const r = Number(rpm);
      const b = Number(burst);
      if (
        !Number.isSafeInteger(r) ||
        r < 1 ||
        r > 100_000 ||
        !Number.isSafeInteger(b) ||
        b < 1 ||
        b > 10_000
      ) {
        setError(
          "Requests per minute must be 1–100,000 and burst must be 1–10,000.",
        );
        return;
      }
      rateLimit = { requestsPerMinute: r, burst: b };
    }
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const updated = await api.updateRateLimit(
        deployment.id,
        {
          expectedVersion: metadataVersionOf(deployment),
          rateLimit,
        },
        { idempotencyKey: newIdempotencyKey("ratelimit") },
      );
      setNotice(enabled ? "Rate limit saved." : "Rate limit turned off.");
      onUpdated?.(updated);
    } catch (err) {
      setError(errorText(err, "Failed to update rate limit."));
    } finally {
      setSaving(false);
    }
  };

  return (
    <SettingsCard
      title="Public endpoint rate limit"
      description="Throttle public endpoint traffic per minute with a configurable burst allowance."
      testId="settings-rate-limit"
    >
      <FormControlLabel
        control={
          <Switch
            checked={enabled}
            disabled={!canManage || saving}
            onChange={(e) => setEnabled(e.target.checked)}
            inputProps={{ "data-testid": "rate-limit-toggle" }}
          />
        }
        label="Enforce public request rate limit"
      />
      {enabled ? (
        <Box sx={{ display: "flex", gap: 1.5, flexWrap: "wrap" }}>
          <TextField
            size="small"
            type="number"
            label="Requests / minute (1–100,000)"
            value={rpm}
            onChange={(e) => setRpm(e.target.value)}
            disabled={!canManage || saving}
            inputProps={{ min: 1, max: 100000, "data-testid": "rate-limit-rpm" }}
          />
          <TextField
            size="small"
            type="number"
            label="Burst (1–10,000)"
            value={burst}
            onChange={(e) => setBurst(e.target.value)}
            disabled={!canManage || saving}
            inputProps={{ min: 1, max: 10000, "data-testid": "rate-limit-burst" }}
          />
        </Box>
      ) : null}
      <Box>
        <Button
          size="small"
          variant="contained"
          disabled={!canManage || saving}
          onClick={handleSave}
          data-testid="rate-limit-save"
        >
          {saving ? "Saving…" : "Save rate limit"}
        </Button>
      </Box>
      <FeedbackBanners
        error={error}
        notice={notice}
        onRefresh={() => onUpdated?.()}
        testIdPrefix="rate-limit"
      />
    </SettingsCard>
  );
}

RateLimitCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

function MaintenanceModeCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  const existing = deployment.maintenance || null;
  const [enabled, setEnabled] = useState(Boolean(existing?.enabled));
  const [message, setMessage] = useState(existing?.message ?? "");
  const [retryAfter, setRetryAfter] = useState(
    String(existing?.retryAfterSeconds ?? 300),
  );
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    const cur = deployment.maintenance || null;
    setEnabled(Boolean(cur?.enabled));
    setMessage(cur?.message ?? "");
    setRetryAfter(String(cur?.retryAfterSeconds ?? 300));
  }, [deployment.id, deployment.maintenance]);

  const handleSave = async () => {
    if (typeof api?.updateMaintenance !== "function") return;
    const secs = Number(retryAfter);
    if (!Number.isSafeInteger(secs) || secs < 30 || secs > 86_400) {
      setError("Retry-After must be an integer between 30 and 86,400 seconds.");
      return;
    }
    if ([...message.trim()].length > 200) {
      setError("Maintenance message must be at most 200 characters.");
      return;
    }
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const updated = await api.updateMaintenance(
        deployment.id,
        {
          expectedVersion: metadataVersionOf(deployment),
          maintenance: {
            enabled,
            ...(message.trim() ? { message: message.trim() } : {}),
            retryAfterSeconds: secs,
          },
        },
        { idempotencyKey: newIdempotencyKey("maintenance") },
      );
      setNotice(
        enabled
          ? "Maintenance mode enabled (endpoint returns HTTP 503)."
          : "Maintenance mode disabled.",
      );
      onUpdated?.(updated);
    } catch (err) {
      setError(errorText(err, "Failed to update maintenance mode."));
    } finally {
      setSaving(false);
    }
  };

  return (
    <SettingsCard
      title="Maintenance mode"
      description="Temporarily answer public endpoint requests with HTTP 503 and a Retry-After header."
      testId="settings-maintenance"
    >
      <FormControlLabel
        control={
          <Switch
            checked={enabled}
            disabled={!canManage || saving}
            onChange={(e) => setEnabled(e.target.checked)}
            inputProps={{ "data-testid": "maintenance-toggle" }}
          />
        }
        label="Maintenance mode active"
      />
      <TextField
        size="small"
        label="Maintenance message (optional, max 200 chars)"
        placeholder="Scheduled upgrade in progress."
        value={message}
        onChange={(e) => setMessage(e.target.value)}
        disabled={!canManage || saving}
        inputProps={{ maxLength: 200, "data-testid": "maintenance-message" }}
      />
      <TextField
        size="small"
        type="number"
        label="Retry-After seconds (30–86,400)"
        value={retryAfter}
        onChange={(e) => setRetryAfter(e.target.value)}
        disabled={!canManage || saving}
        inputProps={{ min: 30, max: 86400, "data-testid": "maintenance-retry-after" }}
      />
      <Box>
        <Button
          size="small"
          variant="contained"
          disabled={!canManage || saving}
          onClick={handleSave}
          data-testid="maintenance-save"
        >
          {saving ? "Saving…" : "Save maintenance mode"}
        </Button>
      </Box>
      <FeedbackBanners
        error={error}
        notice={notice}
        onRefresh={() => onUpdated?.()}
        testIdPrefix="maintenance"
      />
    </SettingsCard>
  );
}

MaintenanceModeCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

export default function DomainsNetworkSettingsSection({
  deployment,
  canManage,
  onUpdated,
}) {
  return (
    <Box
      data-testid="settings-section-domains"
      sx={{ display: "flex", flexDirection: "column", gap: 2 }}
    >
      {!canManage ? (
        <RoleReadOnlyNotice verb="change domains, networking, rate limits, or maintenance mode" />
      ) : null}
      <CustomDomainsCard deployment={deployment} canManage={canManage} />
      <AllowedOriginsCard deployment={deployment} canManage={canManage} />
      <PrivateNetworkAndRestrictionsCard
        deployment={deployment}
        canManage={canManage}
      />
      <RateLimitCard
        deployment={deployment}
        canManage={canManage}
        onUpdated={onUpdated}
      />
      <MaintenanceModeCard
        deployment={deployment}
        canManage={canManage}
        onUpdated={onUpdated}
      />
    </Box>
  );
}

DomainsNetworkSettingsSection.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

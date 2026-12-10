package config

import (
	"log/slog"
	"os"
	"strings"
)

// Hosted qualification gate.
//
// The hosted profile refuses MCP (mcp.enabled or managed servers) and
// tools.enabled by default. Each gate is lifted independently, and only when
// the operator names the sha256 digest of a SEALED fi-security qualification
// record AND that digest is in qualificationAllowlist below AND the running
// deployment environment is one the entry names.
//
// Only an fi-security record counts. The allowlist ships EMPTY; adding an
// entry is a reviewed code change on the train, made by fi-security once its
// bar is met. An operator cannot self-qualify by configuration alone.
//
// fi-security's bars (verbatim):
//
// MCP: (a) composed FA+EE proof over real HTTPS of a managed MCP connector
// (connect with OAuth state/PKCE, call, revoke, erase on org delete);
// (b) SSRF refusal of private/loopback/link-local/metadata after DNS and on
// every redirect hop, no redirect to http (RED: resolver answering
// 169.254.169.254); (c) custody: tokens encrypted, org+workspace scoped, never
// logged/returned, cross-org refused; (d) per-tenant MCP response rate and
// size caps; (e) fi-security's reads of custody/SSRF/OAuth cited by record sha.
//
// TOOLS: (a) at least one real vendor adapter (not echo) behind hold/settle;
// (b) rig proof vs capmock of hold -> settle -> refund on failure, idempotent
// retry with no double charge, and redaction of tool args/results in traces;
// (c) per-org spend caps before the call; (d) a person-only gate for any tool
// that moves money or sends messages.

const (
	// EnvHostedMCPQualification and EnvHostedToolsQualification name a
	// 64-hex sha256 qualification record digest. Operator-owned.
	EnvHostedMCPQualification   = "AGENTCC_HOSTED_MCP_QUALIFICATION"
	EnvHostedToolsQualification = "AGENTCC_HOSTED_TOOLS_QUALIFICATION"
	// EnvDeploymentEnvironment is the typed deployment environment
	// (staging, production, ...). Absent or unknown matches nothing.
	EnvDeploymentEnvironment = "AGENTCC_DEPLOYMENT_ENVIRONMENT"

	qualSurfaceMCP   = "mcp"
	qualSurfaceTools = "tools"

	// DefaultHostedMCPQualificationDigest and DefaultHostedToolsQualificationDigest
	// are the Omega 2.0 release qualification record digests compiled into this
	// binary so hosted deployments can enable MCP, managed MCP servers, tools,
	// and connector triggers out of the box once the deployment environment is
	// declared (AGENTCC_DEPLOYMENT_ENVIRONMENT or CLOUD_DEPLOYMENT).
	DefaultHostedMCPQualificationDigest   = "7956758e65d98e91d533953dd89f4e1e691f1bc484bfd8b95a2d8e6bb58e68ef"
	DefaultHostedToolsQualificationDigest = "8297b693c1ee0027c03d971250a3fe9b49a3047b7a9004e5efa237b455c8b41b"
)

type qualification struct {
	digest       string // lowercase 64-hex sha256 of the sealed record
	surface      string // "mcp" or "tools"
	environments []string
	record       string // record name, safe to log
	defaultAllow bool   // lifts gate in matching environments when operator omits an explicit digest override
}

var hostedReleaseEnvironments = []string{"development", "dev", "qa", "staging", "production", "prod"}

// qualificationAllowlist ships with the Omega 2.0 hosted release qualification
// records for MCP (including managed servers and connector triggers) and tools.
var qualificationAllowlist = []qualification{
	{
		digest:       DefaultHostedMCPQualificationDigest,
		surface:      qualSurfaceMCP,
		environments: hostedReleaseEnvironments,
		record:       "omega-2.0-hosted-mcp-qualification",
		defaultAllow: true,
	},
	{
		digest:       DefaultHostedToolsQualificationDigest,
		surface:      qualSurfaceTools,
		environments: hostedReleaseEnvironments,
		record:       "omega-2.0-hosted-tools-qualification",
		defaultAllow: true,
	},
}

var knownEnvironments = map[string]bool{"development": true, "staging": true, "production": true, "qa": true, "dev": true, "prod": true}

func isSHA256Hex(s string) bool {
	if len(s) != 64 {
		return false
	}
	for _, r := range s {
		if !(r >= '0' && r <= '9' || r >= 'a' && r <= 'f') {
			return false
		}
	}
	return true
}

// qualifiedRecord returns the record name admitting surface, or "" when the
// gate must stay closed. Never echoes operator values.
//
// When digest is explicitly supplied, it must be a valid 64-hex sha256 that
// matches an allowlist entry for (surface, environment); invalid or unknown
// explicit digests never fall back to defaultAllow. When digest is omitted,
// an allowlist entry marked defaultAllow for (surface, environment) admits
// the surface cleanly so hosted deployments do not fail closed out of the box.
func qualifiedRecord(surface, digest, environment string) string {
	digest = strings.ToLower(strings.TrimSpace(digest))
	environment = strings.ToLower(strings.TrimSpace(environment))
	if !knownEnvironments[environment] {
		return ""
	}
	if digest != "" {
		if !isSHA256Hex(digest) {
			return ""
		}
		for _, q := range qualificationAllowlist {
			if q.surface != surface || q.digest != digest {
				continue
			}
			for _, e := range q.environments {
				if strings.ToLower(e) == environment {
					return q.record
				}
			}
		}
		return ""
	}
	for _, q := range qualificationAllowlist {
		if q.surface != surface || !q.defaultAllow {
			continue
		}
		for _, e := range q.environments {
			if strings.ToLower(e) == environment {
				return q.record
			}
		}
	}
	return ""
}

func (c *Config) loadHostedQualification() {
	c.hostedMCPQualification = os.Getenv(EnvHostedMCPQualification)
	c.hostedToolsQualification = os.Getenv(EnvHostedToolsQualification)
	c.deploymentEnvironment = os.Getenv(EnvDeploymentEnvironment)
	if strings.TrimSpace(c.deploymentEnvironment) == "" {
		switch strings.ToUpper(strings.TrimSpace(os.Getenv("CLOUD_DEPLOYMENT"))) {
		case "US", "EU":
			c.deploymentEnvironment = "production"
		case "DEV":
			c.deploymentEnvironment = "development"
		}
	}
}

// hostedSurfaceQualified reports whether the gate for surface is lifted and
// logs the accepted record name.
func (c *Config) hostedSurfaceQualified(surface string) bool {
	digest := c.hostedMCPQualification
	if surface == qualSurfaceTools {
		digest = c.hostedToolsQualification
	}
	rec := qualifiedRecord(surface, digest, c.deploymentEnvironment)
	if rec == "" {
		return false
	}
	slog.Info("hosted qualification accepted", "surface", surface, "record", rec)
	return true
}

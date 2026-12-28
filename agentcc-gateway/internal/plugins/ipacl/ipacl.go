package ipacl

import (
	"context"
	"log/slog"
	"net"
	"net/http"
	"strings"
	"sync"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Plugin implements IP-based access control as a pipeline plugin.
// Priority 10: runs first so blocked IPs are rejected before auth or any processing.
type Plugin struct {
	enabled     bool
	restricted  bool // the config lists allow entries, usable or not
	allow       []net.IPNet
	deny        []net.IPNet
	tenantStore *tenant.Store
	orgNets     sync.Map // orgID -> *orgACLNets (cached parsed CIDRs per org)
}

// orgACLNets holds parsed CIDR networks for a single org.
type orgACLNets struct {
	src   *tenant.IPACLConfig // the org ACL these networks were parsed from
	allow []net.IPNet
	deny  []net.IPNet
}

// New creates a new IP ACL plugin from config.
func New(cfg config.IPACLConfig, tenantStore *tenant.Store) *Plugin {
	p := &Plugin{enabled: cfg.Enabled, restricted: len(cfg.Allow) > 0, tenantStore: tenantStore}

	for _, cidr := range cfg.Allow {
		if n := parseCIDROrIP(cidr); n != nil {
			p.allow = append(p.allow, *n)
		} else {
			slog.Warn("ip_acl: invalid allow entry, skipping", "entry", cidr)
		}
	}

	for _, cidr := range cfg.Deny {
		if n := parseCIDROrIP(cidr); n != nil {
			p.deny = append(p.deny, *n)
		} else {
			slog.Warn("ip_acl: invalid deny entry, skipping", "entry", cidr)
		}
	}
	if p.enabled && p.restricted && len(p.allow) == 0 {
		slog.Warn("ip_acl: no allow entry is a valid IP address or CIDR range, denying all requests",
			"entries", len(cfg.Allow))
	}

	return p
}

func (p *Plugin) Name() string  { return "ipacl" }
func (p *Plugin) Priority() int { return 10 } // Earliest: block bad IPs before any processing.

// IsAccessGate marks the address lists as an access check (pipeline.AccessGate).
func (p *Plugin) IsAccessGate() bool { return true }

// AllowCount returns the number of allow rules.
func (p *Plugin) AllowCount() int { return len(p.allow) }

// DenyCount returns the number of deny rules.
func (p *Plugin) DenyCount() int { return len(p.deny) }

// ProcessRequest checks the client IP against allow/deny lists (global then per-org).
func (p *Plugin) ProcessRequest(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if err := p.checkACL(net.ParseIP(rc.Metadata["client_ip"]), rc.Metadata[tenant.MetadataKeyOrgID], rc.RequestID); err != nil {
		return pipeline.ResultError(err)
	}
	return pipeline.ResultContinue()
}

// CheckClient applies every IP rule the request pipeline applies to a key's
// request: the gateway's ip_acl (this plugin's global lists), the ip_acl of
// the key's org, then the key's own allowed_ips. It returns nil when ip passes
// them all, otherwise the pipeline's 403. KeyAuth calls it on every key-gated
// path, since many of those routes never run the pipeline.
//
// A nil p is the gateway with ip_acl off, where the pipeline has no ipacl
// plugin: only the key's allowed_ips apply. orgID is the key's org and
// keyAllowedIPs its allowed_ips; both are empty for a request with no key.
func (p *Plugin) CheckClient(ip net.IP, orgID string, keyAllowedIPs []string, requestID string) *models.APIError {
	if p != nil {
		if err := p.checkACL(ip, orgID, requestID); err != nil {
			return err
		}
	}
	return CheckKeyIP(ip, keyAllowedIPs)
}

// CheckKeyIP applies a key's allowed_ips: nil when the key has none or ip is in
// one of them, otherwise a 403. The auth plugin and CheckClient both use it.
func CheckKeyIP(ip net.IP, allowedIPs []string) *models.APIError {
	if len(allowedIPs) == 0 {
		return nil
	}
	if ip == nil || !CheckIP(ip, allowedIPs) {
		return models.ErrForbidden("API key is not authorized from this IP address")
	}
	return nil
}

// checkACL applies the global lists, when ip_acl is enabled, then the ip_acl
// of orgID when that org enables one.
func (p *Plugin) checkACL(clientIP net.IP, orgID, requestID string) *models.APIError {
	// Global ACL check.
	if p.enabled {
		if clientIP == nil {
			return models.ErrForbidden("Client IP address could not be determined")
		}

		// Deny list takes precedence.
		if p.matchesAny(clientIP, p.deny) {
			slog.Warn("ip_acl: request denied",
				"ip", clientIP.String(),
				"reason", "global_deny_list",
				"request_id", requestID,
			)
			return models.ErrForbidden("Access denied: IP address is not allowed")
		}

		// If the allow list has entries, IP must match one. A list whose
		// entries are all unusable matches nothing, so it denies (fail closed).
		if p.restricted && !p.matchesAny(clientIP, p.allow) {
			slog.Warn("ip_acl: request denied",
				"ip", clientIP.String(),
				"reason", "not_in_global_allow_list",
				"request_id", requestID,
			)
			return models.ErrForbidden("Access denied: IP address is not allowed")
		}
	}

	// Per-org ACL check (runs even if global ACL is disabled — org can have its own).
	// Every request of an organization's key comes through here, so this is also
	// where it waits for the organization's settings. The wait is short, and does
	// not end when the caller goes away.
	if p.tenantStore != nil && orgID != "" {
		if !p.tenantStore.SettingsReady(orgID) {
			return errSettingsNotLoaded(p.tenantStore.SettingsUnusable(orgID))
		}
		orgCfg := p.tenantStore.Get(orgID)
		if orgCfg != nil && orgCfg.IPACL != nil && orgCfg.IPACL.Enabled {
			if clientIP == nil {
				return models.ErrForbidden("Client IP address could not be determined")
			}
			nets := p.getOrgNets(orgID, orgCfg.IPACL)

			if p.matchesAny(clientIP, nets.deny) {
				slog.Warn("ip_acl: request denied by org acl",
					"ip", clientIP.String(),
					"org_id", orgID,
					"reason", "org_deny_list",
					"request_id", requestID,
				)
				return models.ErrForbidden("Access denied: IP address is not allowed")
			}

			// Entries as configured, not as parsed: see the global list.
			if len(orgCfg.IPACL.Allow) > 0 && !p.matchesAny(clientIP, nets.allow) {
				slog.Warn("ip_acl: request denied by org acl",
					"ip", clientIP.String(),
					"org_id", orgID,
					"reason", "not_in_org_allow_list",
					"request_id", requestID,
				)
				return models.ErrForbidden("Access denied: IP address is not allowed")
			}
		}
	}

	return nil
}

// settingsRetryAfterSec is the Retry-After of errSettingsNotLoaded.
const settingsRetryAfterSec = 5

// errSettingsNotLoaded is the retryable 503 for a call of an organization whose
// settings this gateway does not have yet: middleware.ErrGatewayStarting for the
// other half of a start. Where the saved settings are unusable, somebody has to
// correct them first, and it says so.
func errSettingsNotLoaded(unusable bool) *models.APIError {
	message := "The gateway has not loaded the settings of your organization yet. Please retry shortly."
	if unusable {
		message = "The saved settings of your organization cannot be used, so its calls are refused. An administrator has to correct the settings and save them."
	}
	return &models.APIError{
		Status:        http.StatusServiceUnavailable,
		Type:          models.ErrTypeServer,
		Code:          "gateway_starting",
		Message:       message,
		RetryAfterSec: settingsRetryAfterSec,
	}
}

// getOrgNets returns cached parsed CIDR networks for an org's ACL, parsing
// them when the org has none cached or its ACL is not the one they came from.
// The tenant store replaces an org's config on every change and never edits
// it, so a new ACL is a new pointer: the cache follows a change on the next
// request even where nothing calls InvalidateOrg, as for KeyAuth's instance.
func (p *Plugin) getOrgNets(orgID string, acl *tenant.IPACLConfig) *orgACLNets {
	if v, ok := p.orgNets.Load(orgID); ok {
		if nets := v.(*orgACLNets); nets.src == acl {
			return nets
		}
	}

	nets := &orgACLNets{src: acl}
	for _, cidr := range acl.Allow {
		if n := parseCIDROrIP(cidr); n != nil {
			nets.allow = append(nets.allow, *n)
		} else {
			slog.Warn("ip_acl: invalid org allow entry, skipping", "org_id", orgID, "entry", cidr)
		}
	}
	for _, cidr := range acl.Deny {
		if n := parseCIDROrIP(cidr); n != nil {
			nets.deny = append(nets.deny, *n)
		} else {
			slog.Warn("ip_acl: invalid org deny entry, skipping", "org_id", orgID, "entry", cidr)
		}
	}

	if len(acl.Allow) > 0 && len(nets.allow) == 0 {
		slog.Warn("ip_acl: no org allow entry is a valid IP address or CIDR range, denying all requests of the org",
			"org_id", orgID, "entries", len(acl.Allow))
	}

	p.orgNets.Store(orgID, nets)
	return nets
}

// ProcessResponse is a no-op for IP ACL.
func (p *Plugin) ProcessResponse(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// InvalidateOrg removes cached parsed CIDRs for an org so updated config is reloaded.
func (p *Plugin) InvalidateOrg(orgID string) {
	if p == nil || orgID == "" {
		return
	}
	p.orgNets.Delete(orgID)
}

// CheckIP checks a single IP against the allow/deny lists.
// Returns true if the IP is allowed, false if denied.
// Exported for per-key IP checking by the auth plugin.
func CheckIP(ip net.IP, allowedCIDRs []string) bool {
	for _, cidr := range allowedCIDRs {
		n := parseCIDROrIP(cidr)
		if n != nil && n.Contains(ip) {
			return true
		}
	}
	return false
}

func (p *Plugin) matchesAny(ip net.IP, networks []net.IPNet) bool {
	for _, n := range networks {
		if n.Contains(ip) {
			return true
		}
	}
	return false
}

// parseCIDROrIP parses a CIDR string or a bare IP address into a net.IPNet.
func parseCIDROrIP(s string) *net.IPNet {
	s = strings.TrimSpace(s)
	if s == "" {
		return nil
	}

	// Try CIDR first.
	_, n, err := net.ParseCIDR(s)
	if err == nil {
		return n
	}

	// Try bare IP — wrap in /32 or /128.
	ip := net.ParseIP(s)
	if ip == nil {
		return nil
	}
	if ip.To4() != nil {
		return &net.IPNet{IP: ip.To4(), Mask: net.CIDRMask(32, 32)}
	}
	return &net.IPNet{IP: ip, Mask: net.CIDRMask(128, 128)}
}

package accountpool

import (
	"context"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"strings"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

// allowInsecureLoopbackForTest may ONLY be toggled inside *_test.go so unit tests
// using httptest.Server on loopback can exercise OAuth & live model fetch flows
// without weakening production SSRF defenses.
var allowInsecureLoopbackForTest atomic.Bool

// refuseRedirects prevents HTTP clients from following 301/302/307/308 redirects
// during OAuth token exchange, token refresh, or live model discovery.
func refuseRedirects(_ *http.Request, _ []*http.Request) error {
	return http.ErrUseLastResponse
}

// isSafeOAuthURL validates outbound OAuth and provider BaseURL destinations.
// In production:
//   - Scheme MUST be strictly https.
//   - Userinfo credentials in the URL are rejected.
//   - Loopback (127.0.0.0/8, ::1, localhost, *.localhost), RFC1918 (10/8, 172.16/12, 192.168/16),
//     CGNAT (100.64/10), ULA (fc00::/7), link-local/cloud metadata (169.254/16, fe80::/10,
//     metadata.google.internal, etc.), unspecified (0.0.0.0, ::), and multicast/broadcast IPs
//     are ALL refused.
func isSafeOAuthURL(raw string) bool {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" || strings.ContainsAny(trimmed, " \t\r\n") {
		return false
	}
	u, err := url.Parse(trimmed)
	if err != nil || u.Host == "" || u.User != nil {
		return false
	}
	scheme := strings.ToLower(u.Scheme)
	if scheme != "https" && scheme != "http" {
		return false
	}
	host := strings.ToLower(strings.TrimSuffix(u.Hostname(), "."))
	if host == "" || strings.Contains(host, "%") {
		return false
	}
	if netguard.IsMetadataHost(host) {
		return false
	}

	isLoopbackHost := host == "localhost" || strings.HasSuffix(host, ".localhost")
	if ip := net.ParseIP(host); ip != nil {
		cls := netguard.Classify(ip)
		if cls == netguard.Loopback {
			return allowInsecureLoopbackForTest.Load()
		}
		if cls != netguard.Public {
			return false
		}
		return scheme == "https"
	}

	if isLoopbackHost {
		return allowInsecureLoopbackForTest.Load()
	}
	return scheme == "https"
}

// isSafeOAuthRedirectURI validates a browser OAuth redirect_uri. Unlike auth_url
// and token_url (which the gateway calls server-side and must strictly be public
// HTTPS), redirect_uri is a browser redirect target per RFC 8252 §7.3, so http
// on loopback (localhost / 127.0.0.1 / ::1) is permitted for self-hosted local
// installations while cloud metadata, userinfo, and non-HTTP schemes stay blocked.
func isSafeOAuthRedirectURI(raw string) bool {
	if isSafeOAuthURL(raw) {
		return true
	}
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" || strings.ContainsAny(trimmed, " \t\r\n") {
		return false
	}
	u, err := url.Parse(trimmed)
	if err != nil || u.Host == "" || u.User != nil {
		return false
	}
	scheme := strings.ToLower(u.Scheme)
	if scheme != "http" && scheme != "https" {
		return false
	}
	host := strings.ToLower(strings.TrimSuffix(u.Hostname(), "."))
	if host == "" || strings.Contains(host, "%") || netguard.IsMetadataHost(host) {
		return false
	}
	return isLoopbackHostName(host)
}

// officialProviderBaseURLHosts defines the explicit per-provider official HTTPS
// host allowlist for Connected Accounts base_url overrides. Wildcard entries
// (e.g. "*.openai.azure.com" or "bedrock-runtime.*.amazonaws.com") match only a
// single non-empty DNS label (letters, digits, hyphens).
var officialProviderBaseURLHosts = map[string][]string{
	"openai":        {"api.openai.com"},
	"openai-codex":  {"chatgpt.com"},
	"codex":         {"chatgpt.com"},
	"chatgpt":       {"chatgpt.com"},
	"anthropic":     {"api.anthropic.com"},
	"google":        {"generativelanguage.googleapis.com", "*.aiplatform.googleapis.com"},
	"gemini":        {"generativelanguage.googleapis.com"},
	"vertex":        {"*.aiplatform.googleapis.com"},
	"github-models": {"models.inference.ai.azure.com", "models.github.ai"},
	"github":        {"models.inference.ai.azure.com", "models.github.ai"},
	"xai":           {"api.x.ai"},
	"grok":          {"api.x.ai"},
	"kimi":          {"api.moonshot.ai", "api.moonshot.cn"},
	"moonshot":      {"api.moonshot.ai", "api.moonshot.cn"},
	"devin":         {"api.devin.ai"},
	"cognition":     {"api.devin.ai"},
	"meta":          {"api.llama.com"},
	"llama":         {"api.llama.com"},
	"deepseek":      {"api.deepseek.com"},
	"mistral":       {"api.mistral.ai"},
	"groq":          {"api.groq.com"},
	"qwen":          {"dashscope-intl.aliyuncs.com", "dashscope.aliyuncs.com"},
	"dashscope":     {"dashscope-intl.aliyuncs.com", "dashscope.aliyuncs.com"},
	"alibaba":       {"dashscope-intl.aliyuncs.com", "dashscope.aliyuncs.com"},
	"openrouter":    {"openrouter.ai"},
	"azure": {
		"models.inference.ai.azure.com",
		"*.openai.azure.com",
		"*.services.ai.azure.com",
		"*.cognitiveservices.azure.com",
	},
	"bedrock": {"bedrock-runtime.*.amazonaws.com"},
	"aws":     {"bedrock-runtime.*.amazonaws.com"},
}

func isLoopbackHostName(host string) bool {
	if host == "localhost" || strings.HasSuffix(host, ".localhost") {
		return true
	}
	if ip := net.ParseIP(host); ip != nil {
		return netguard.Classify(ip) == netguard.Loopback
	}
	return false
}

func isValidDNSLabel(label string) bool {
	if len(label) == 0 || len(label) > 63 {
		return false
	}
	for i := 0; i < len(label); i++ {
		c := label[i]
		isAlphaNum := (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9')
		if !isAlphaNum && c != '-' {
			return false
		}
		if (i == 0 || i == len(label)-1) && c == '-' {
			return false
		}
	}
	return true
}

func matchAllowedHostPattern(host, pattern string) bool {
	host = strings.ToLower(strings.TrimSuffix(strings.TrimSpace(host), "."))
	pattern = strings.ToLower(strings.TrimSuffix(strings.TrimSpace(pattern), "."))
	if host == "" || pattern == "" {
		return false
	}
	if !strings.Contains(pattern, "*") {
		return host == pattern
	}
	prefix, suffix, ok := strings.Cut(pattern, "*")
	if !ok || strings.Contains(suffix, "*") {
		return false
	}
	if !strings.HasPrefix(host, prefix) || !strings.HasSuffix(host, suffix) {
		return false
	}
	middle := host[len(prefix) : len(host)-len(suffix)]
	return isValidDNSLabel(middle)
}

// IsAllowedProviderBaseURL validates a Connected Account base_url against SSRF
// rules and the explicit per-provider official HTTPS host allowlist.
//   - Empty base_url is always allowed (uses the provider's official default).
//   - OAuth accounts allow validated HTTPS base_url ONLY for custom/custom-oidc
//     and official Azure hosts (azure/azure-entra). All other built-in OAuth
//     providers stay strictly pinned to their official upstream.
//   - Built-in providers only allow their official HTTPS hosts.
//   - "custom" providers still require strict HTTPS public-host SSRF validation.
func IsAllowedProviderBaseURL(provider string, authType AuthType, oauthProvider, raw string) bool {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return true
	}
	if !isSafeOAuthURL(trimmed) {
		return false
	}
	u, err := url.Parse(trimmed)
	if err != nil || u.Host == "" {
		return false
	}
	host := strings.ToLower(strings.TrimSuffix(u.Hostname(), "."))
	if allowInsecureLoopbackForTest.Load() && isLoopbackHostName(host) {
		return true
	}
	prov := strings.ToLower(strings.TrimSpace(provider))
	oauthProv := NormalizeOAuthProviderID(oauthProvider)
	if IsOAuthAuthType(authType) {
		if prov == "custom" || prov == "custom-oidc" || (prov == "" && oauthProv == "custom-oidc") {
			return strings.EqualFold(u.Scheme, "https")
		}
		if prov == "azure" || prov == "azure-entra" || (prov == "" && oauthProv == "azure-entra") {
			if !strings.EqualFold(u.Scheme, "https") {
				return false
			}
			for _, pat := range officialProviderBaseURLHosts["azure"] {
				if matchAllowedHostPattern(host, pat) {
					return true
				}
			}
			return false
		}
		return false
	}
	if prov == "custom" || prov == "custom-oidc" {
		// Still requires strict HTTPS public host via isSafeOAuthURL above.
		return strings.EqualFold(u.Scheme, "https")
	}
	allowed, known := officialProviderBaseURLHosts[prov]
	if !known {
		// Fail closed for unknown providers rather than permitting arbitrary hosts.
		return false
	}
	if !strings.EqualFold(u.Scheme, "https") {
		return false
	}
	for _, pat := range allowed {
		if matchAllowedHostPattern(host, pat) {
			return true
		}
	}
	return false
}

// isAllowedCodexEndpoint strictly pins the Codex Responses upstream to
// https://chatgpt.com (or loopback exclusively when allowInsecureLoopbackForTest is set).
func isAllowedCodexEndpoint(raw string) bool {
	trimmed := strings.TrimSpace(raw)
	if !isSafeOAuthURL(trimmed) {
		return false
	}
	u, err := url.Parse(trimmed)
	if err != nil || u.Host == "" {
		return false
	}
	host := strings.ToLower(strings.TrimSuffix(u.Hostname(), "."))
	if allowInsecureLoopbackForTest.Load() && isLoopbackHostName(host) {
		return true
	}
	return strings.EqualFold(u.Scheme, "https") && host == "chatgpt.com"
}

// ssrfSafeDialContext resolves DNS and refuses any connection whose destination IP
// is not strictly public (loopback, RFC1918, CGNAT, ULA, link-local, cloud metadata,
// unspecified, multicast, broadcast, or embedded IPv4-in-IPv6 private/forbidden ranges).
func ssrfSafeDialContext() func(ctx context.Context, network, address string) (net.Conn, error) {
	base := net.Dialer{
		Timeout:   10 * time.Second,
		KeepAlive: 30 * time.Second,
	}
	prodDial := netguard.DialContext(base, false)
	return func(ctx context.Context, network, address string) (net.Conn, error) {
		if !allowInsecureLoopbackForTest.Load() {
			return prodDial(ctx, network, address)
		}
		// Test-only mode: still block metadata hosts and all non-loopback private/forbidden IPs.
		if host, _, err := net.SplitHostPort(address); err == nil && netguard.IsMetadataHost(host) {
			return nil, fmt.Errorf("refused to connect: cloud metadata host is not allowed")
		}
		d := base
		d.Control = func(_, addr string, _ syscall.RawConn) error {
			host, _, err := net.SplitHostPort(addr)
			if err != nil {
				return fmt.Errorf("refused to connect: invalid address")
			}
			if idx := strings.IndexByte(host, '%'); idx >= 0 {
				host = host[:idx]
			}
			ip := net.ParseIP(host)
			if ip == nil {
				return fmt.Errorf("refused to connect: invalid IP")
			}
			cls := netguard.Classify(ip)
			if cls != netguard.Public && cls != netguard.Loopback {
				return &netguard.BlockedError{IP: ip, Class: cls}
			}
			return nil
		}
		return d.DialContext(ctx, network, address)
	}
}

// newSSRFSafeHTTPClient creates an HTTP client hardened against SSRF and redirect attacks.
func newSSRFSafeHTTPClient(timeout time.Duration) *http.Client {
	if timeout <= 0 {
		timeout = 15 * time.Second
	}
	transport := answer.Transport(&http.Transport{
		DialContext:           ssrfSafeDialContext(),
		ForceAttemptHTTP2:     true,
		MaxIdleConns:          32,
		IdleConnTimeout:       60 * time.Second,
		TLSHandshakeTimeout:   10 * time.Second,
		ExpectContinueTimeout: 1 * time.Second,
	})
	return &http.Client{
		Timeout:       timeout,
		Transport:     transport,
		CheckRedirect: refuseRedirects,
	}
}

// wrapHTTPClientNoRedirect returns an SSRF-safe client if c is nil, or a shallow copy
// of c with CheckRedirect forced to refuseRedirects so redirects are never followed.
func wrapHTTPClientNoRedirect(c *http.Client, defaultTimeout time.Duration) *http.Client {
	if c == nil {
		return newSSRFSafeHTTPClient(defaultTimeout)
	}
	cp := *c
	cp.CheckRedirect = refuseRedirects
	return &cp
}

package middleware

import (
	"context"
	"log/slog"
	"net"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// ClientIP is the client IP address of a request, as every IP rule in the
// gateway reads it: KeyAuth, and the request pipeline (ip_acl and a key's
// allowed_ips) through rc.Metadata["client_ip"].
//
// It is the address TrustedClientIP resolved for the request. A request that
// did not pass through TrustedClientIP gets the TCP peer address, never a
// header: X-Forwarded-For and X-Real-IP are whatever the caller sent unless a
// proxy the gateway trusts wrote them.
func ClientIP(r *http.Request) string {
	if ip, ok := r.Context().Value(clientIPContextKey{}).(string); ok {
		return ip
	}
	return peerIP(r)
}

type clientIPContextKey struct{}

// WithClientIP returns a copy of ctx carrying ip as the client IP ClientIP
// reads. A request the gateway builds itself to serve a caller's request (an
// A2A task's model call) carries that request's ClientIP this way, so every
// IP rule judges it by the caller's address. ip must be an address ClientIP
// returned, never one a caller sent.
func WithClientIP(ctx context.Context, ip string) context.Context {
	return context.WithValue(ctx, clientIPContextKey{}, ip)
}

// TrustedClientIP returns middleware that resolves each request's client IP
// with resolver and records it for ClientIP. It must wrap every handler that
// reads ClientIP, KeyAuth included.
func TrustedClientIP(resolver *ClientIPResolver) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			ctx := context.WithValue(r.Context(), clientIPContextKey{}, resolver.Resolve(r))
			next.ServeHTTP(w, r.WithContext(ctx))
		})
	}
}

// ClientIPResolver derives a request's client IP from the proxies the gateway
// is told to trust (server.trusted_proxies or server.trusted_hops). The zero
// value, and a nil resolver, trust no proxy: the client is the TCP peer and
// X-Forwarded-For and X-Real-IP are ignored. With neither server setting, the
// gateway reads ip_acl.trusted_proxies on every route (ReadIPACLTrustedProxies).
type ClientIPResolver struct {
	proxies   []*net.IPNet
	hops      int
	videoHops int // ip_acl.trusted_proxies hops, read on every route (the name predates that)
}

// ReadIPACLTrustedProxies makes every route take its
// client from ip_acl.trusted_proxies, n hops in front of the gateway
// (HopsClientIP), while the resolver trusts no proxy of its own. With
// server.trusted_proxies or server.trusted_hops set, every route reads those
// and n is not read. A nil resolver stays nil:
// it trusts no proxy on any route.
func (c *ClientIPResolver) ReadIPACLTrustedProxies(n int) {
	if c != nil {
		c.videoHops = n
	}
}

// IsVideoPath reports whether path is one of the video routes (/v1/videos
// and every path under it). The router serves canonical paths only, so the
// path a handler runs for is the path read here.
func IsVideoPath(path string) bool {
	return path == "/v1/videos" || strings.HasPrefix(path, "/v1/videos/")
}

// HopsClientIP returns the client address with hops proxies in front of the
// gateway, each appending the address it received the request from: the
// hops-th X-Forwarded-For entry from the right. Entries further left were
// supplied by the caller and are ignored. With hops 0 or less, or a request
// carrying fewer entries than hops (it did not pass through the chain), the
// client is the TCP peer.
//
// A selected entry that is not an IP address yields "", which network checks
// refuse, rather than falling back to the proxy's own (possibly allowed)
// address.
func HopsClientIP(r *http.Request, hops int) string {
	peer := peerIP(r)
	if hops <= 0 {
		return peer
	}
	entries := forwardedFor(r)
	if len(entries) < hops {
		return peer
	}
	return canonicalForwardedIP(entries[len(entries)-hops])
}

// canonicalForwardedIP accepts a bare IPv4/IPv6 address, optionally bracketed
// or with a port as some proxies write it, and returns it in canonical form
// or "".
func canonicalForwardedIP(s string) string {
	if host, _, err := net.SplitHostPort(s); err == nil {
		s = host
	}
	s = strings.TrimSuffix(strings.TrimPrefix(s, "["), "]")
	if ip := net.ParseIP(s); ip != nil {
		return ip.String()
	}
	return ""
}

// NewClientIPResolver builds the resolver for the gateway's
// server.trusted_proxies and server.trusted_hops (config.ParseTrustedProxies
// checks them; Validate already refused a config it refuses).
func NewClientIPResolver(server config.ServerConfig) (*ClientIPResolver, error) {
	nets, err := config.ParseTrustedProxies(server.TrustedProxies, server.TrustedHops)
	if err != nil {
		return nil, err
	}
	return &ClientIPResolver{proxies: nets, hops: server.TrustedHops}, nil
}

// ResolvesClientIP reports whether server tells the gateway which proxies to
// trust (server.trusted_proxies or server.trusted_hops), so it can tell a
// caller's own address from a load balancer's. With neither (and no
// ip_acl.trusted_proxies hop count) the IP rules read the TCP peer: right on
// a gateway callers reach directly, but behind a balancer every request
// seems to come from the balancer (TrustedProxyWarnings says so at start-up).
func ResolvesClientIP(server config.ServerConfig) bool {
	return len(server.TrustedProxies) > 0 || server.TrustedHops > 0
}

// OrgIPACLWithoutNodeSwitch reports whether a gateway with cfg enforces orgs'
// ip_acl when its own ip_acl switch is off: wherever org configs can reach it
// (cfg.OrgConfigsArrive), with or without a proxy setting. With none, an
// org's list is checked against the TCP peer, the address a key's
// allowed_ips is checked against too; a proxy setting changes only which
// address is the client (ClientIPResolver.Resolve), never whether the list
// applies. The pipeline's ip_acl (cmd/agentcc buildIPACLPlugin) and the
// KeyAuth gate's (server keyGateIPACL) are both built on this one rule, so
// the model calls and the key-gated routes apply an org's list under the same
// conditions.
func OrgIPACLWithoutNodeSwitch(cfg *config.Config) bool {
	return cfg.OrgConfigsArrive()
}

// TrustsProxies reports whether the resolver trusts proxies of its own
// (server.trusted_proxies or server.trusted_hops) and so reads
// X-Forwarded-For on every route.
func (c *ClientIPResolver) TrustsProxies() bool {
	return c != nil && (len(c.proxies) > 0 || c.hops > 0)
}

// Resolve returns the client IP of r.
//
// With trusted_proxies, X-Forwarded-For is read only when the TCP peer is one
// of them. It is then walked right to left, past every address that is a
// trusted proxy, and the first other entry is the client: entries to its left
// were written by the caller, not by a trusted proxy. When every entry is a
// trusted proxy, the leftmost one is the client.
//
// With trusted_hops N, the client is the Nth X-Forwarded-For entry from the
// right: N is the number of entries the proxies append, the client's
// included (2 for a Google Cloud load balancer, which appends the client and
// its own IP). A request whose header has fewer than N entries did not come
// through them, and its client is the TCP peer. This holds only if every path
// to the gateway passes through those proxies; trusted_proxies does not need
// that.
//
// With neither, every route takes its client from
// ip_acl.trusted_proxies hops (ReadIPACLTrustedProxies, HopsClientIP), or
// with that unset too, the TCP peer.
//
// X-Real-IP is never read: a proxy that appends to X-Forwarded-For can pass a
// caller's own X-Real-IP through unchanged.
func (c *ClientIPResolver) Resolve(r *http.Request) string {
	peer := peerIP(r)
	if !c.TrustsProxies() {
		if c != nil && c.videoHops > 0 {
			return HopsClientIP(r, c.videoHops)
		}
		return peer
	}
	entries := forwardedFor(r)
	if c.hops > 0 {
		if len(entries) < c.hops {
			return peer
		}
		return entries[len(entries)-c.hops]
	}
	if !c.isTrusted(peer) || len(entries) == 0 {
		return peer
	}
	for i := len(entries) - 1; i >= 0; i-- {
		if !c.isTrusted(entries[i]) {
			return entries[i]
		}
	}
	return entries[0]
}

func (c *ClientIPResolver) isTrusted(addr string) bool {
	ip := net.ParseIP(addr)
	if ip == nil {
		return false
	}
	for _, n := range c.proxies {
		if n.Contains(ip) {
			return true
		}
	}
	return false
}

// TrustedProxyWarnings are the start-up warnings about how cfg derives
// client IPs, empty when there is nothing to warn about:
//   - IP rules (ip_acl, or a configured key's allowed_ips) with no trusted
//     proxy: behind a load balancer every request comes from the balancer, so
//     an allow list refuses everyone and a deny list stops no one;
//   - org configs can reach the node (control_plane.url or admin.token), its
//     ip_acl switch is off and no trusted proxy is set: an org's ip_acl applies
//     to the TCP peer, so behind a load balancer an org allow list refuses
//     every caller (advice only: the list is enforced either way);
//   - ip_acl.trusted_proxies set: every route reads it, but only
//     while neither server.trusted_proxies nor server.trusted_hops is set.
//
// Keys synced from the control plane are not known at start-up; Django sets no
// allowed_ips.
func TrustedProxyWarnings(cfg *config.Config) []string {
	var warnings []string
	// ip_acl.trusted_proxies hops resolve the client on every route when
	// neither server setting is set, so they count as a proxy setting here.
	trusts := ResolvesClientIP(cfg.Server) || cfg.IPACL.TrustedProxies > 0
	if !trusts && (cfg.IPACL.Enabled || configKeysHaveAllowedIPs(cfg.Auth.Keys)) {
		warnings = append(warnings, "IP rules (ip_acl, allowed_ips) apply to the TCP peer address because "+
			"server.trusted_proxies is empty; X-Forwarded-For and X-Real-IP are ignored. Behind a load balancer "+
			"or ingress every request comes from it: set server.trusted_proxies to its addresses or CIDRs")
	}
	if !trusts && !cfg.IPACL.Enabled && cfg.OrgConfigsArrive() {
		warnings = append(warnings, OrgIPACLPeerWarning+" because neither server.trusted_proxies nor "+
			"server.trusted_hops is set; behind a load balancer or ingress every request comes from it, so an "+
			"org allow list refuses every caller and a deny list stops no one. Set server.trusted_proxies (the "+
			"load balancer's or ingress's addresses or CIDRs) or server.trusted_hops before an organization "+
			"relies on an IP allow or deny list")
	}
	if cfg.IPACL.TrustedProxies != 0 {
		warnings = append(warnings, "ip_acl.trusted_proxies (a hop count) is read on every route, and only while "+
			"neither server.trusted_proxies nor server.trusted_hops is set; a hop count holds only if every "+
			"path to the gateway passes through those proxies: server.trusted_proxies (their addresses or CIDRs) checks the TCP peer instead")
	}
	return warnings
}

// OrgIPACLPeerWarning starts the start-up warning of a gateway org configs
// reach that sets no proxy setting: an org's ip_acl is enforced there, on the
// TCP peer.
const OrgIPACLPeerWarning = "org ip_acl applies to the TCP peer address on this gateway"

// LogTrustedProxyWarnings logs TrustedProxyWarnings, once at start-up.
func LogTrustedProxyWarnings(cfg *config.Config) {
	for _, msg := range TrustedProxyWarnings(cfg) {
		slog.Warn(msg)
	}
}

func configKeysHaveAllowedIPs(keys []config.AuthKeyConfig) bool {
	for _, k := range keys {
		if len(k.AllowedIPs) > 0 {
			return true
		}
	}
	return false
}

// forwardedFor returns every X-Forwarded-For entry, in order, across repeated
// headers, with surrounding spaces trimmed. Entries are not parsed: one that
// is not an address (such as "unknown") stays as it is, and the IP rules then
// refuse it as an undetermined address.
func forwardedFor(r *http.Request) []string {
	var entries []string
	for _, header := range r.Header.Values("X-Forwarded-For") {
		for _, part := range strings.Split(header, ",") {
			if part = strings.TrimSpace(part); part != "" {
				entries = append(entries, part)
			}
		}
	}
	return entries
}

// peerIP is the host part of the request's TCP peer address.
func peerIP(r *http.Request) string {
	if host, _, err := net.SplitHostPort(r.RemoteAddr); err == nil {
		return host
	}
	return r.RemoteAddr
}

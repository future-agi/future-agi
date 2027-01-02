// Package connectorproxy forwards bounded requests to catalog-fixed vendor URLs.
package connectorproxy

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptrace"
	"net/url"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
	"time"
	"unicode/utf16"
	"unicode/utf8"

	answers "github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pcae"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

type Error struct {
	Status int
	Code   string
}
type Handler struct {
	resolve           func(*http.Request, string) (*manifest.Proxy, *mcp.AuthOverride, *Error)
	transport         http.RoundTripper
	pcaeGate          *pcae.Gate
	effectClassifier  func(serverID, method, path string) pcae.EffectClass
	tenantResolver    func(*http.Request) string
	stateRootResolver func(r *http.Request, tenantID, serverID string) (string, error)
}

// WithPCAEGate attaches a fail-closed Proof-Carrying Agent Execution (PCAE)
// pre-commit gate and authoritative server-side effect classifier to the proxy handler.
func (h *Handler) WithPCAEGate(
	gate *pcae.Gate,
	classifier func(serverID, method, path string) pcae.EffectClass,
) *Handler {
	h.pcaeGate = gate
	h.effectClassifier = classifier
	return h
}

// WithTenantResolver attaches a server-side authenticated tenant resolver used
// when middleware.KeyIdentity and mcp.AuthOverride.TenantID are not present.
func (h *Handler) WithTenantResolver(resolver func(*http.Request) string) *Handler {
	h.tenantResolver = resolver
	return h
}

// WithStateRootResolver attaches a server-authoritative pre-commit state root
// hash resolver for PCAE verification.
func (h *Handler) WithStateRootResolver(
	resolver func(r *http.Request, tenantID, serverID string) (string, error),
) *Handler {
	h.stateRootResolver = resolver
	return h
}

type request struct {
	Method  string            `json:"method"`
	Path    string            `json:"path"`
	Query   map[string]string `json:"query,omitempty"`
	Headers map[string]string `json:"headers,omitempty"`
	Body    json.RawMessage   `json:"body,omitempty"`
}

// NewWithResolver constructs a Handler backed by an explicit declaration/credential
// resolver and RoundTripper. When transport is nil it installs the default
// netguard-protected transport.
func NewWithResolver(
	resolve func(*http.Request, string) (*manifest.Proxy, *mcp.AuthOverride, *Error),
	transport http.RoundTripper,
) *Handler {
	if transport == nil {
		transport = &http.Transport{
			DialContext:            netguard.DialContext(net.Dialer{Timeout: 10 * time.Second}, false),
			DisableCompression:     true,
			DisableKeepAlives:      true,
			TLSHandshakeTimeout:    10 * time.Second,
			MaxResponseHeaderBytes: 64 << 10,
		}
	}
	return &Handler{resolve: resolve, transport: transport}
}

// New uses the same personal credential resolver as the caller's MCP pool.
func New(server *mcp.Server, catalog *manifest.Catalog) *Handler {
	return NewWithResolver(func(r *http.Request, id string) (*manifest.Proxy, *mcp.AuthOverride, *Error) {
		var declaration *manifest.Proxy
		auth, denied := server.ConnectorProxyCredential(r, id, func(raw string) bool {
			ref, err := credtemplate.ParseRef(raw)
			if err != nil || catalog == nil {
				return false
			}
			app := catalog.App(ref.App)
			if app == nil {
				return false
			}
			p := app.Provider(ref.Provider)
			if p == nil || strings.SplitN(p.Version, ".", 2)[0] != strings.SplitN(ref.Version, ".", 2)[0] || p.XGateway == nil {
				return false
			}
			declaration = p.XGateway.Proxy
			return declaration != nil
		})
		if denied != nil {
			return nil, nil, &Error{denied.HTTPStatus, denied.Code}
		}
		return declaration, auth, nil
	}, nil)
}

func limit(n int) int64 {
	if n == 0 {
		return 1 << 20
	}
	return int64(n)
}
func answer(w http.ResponseWriter, status int, code string) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	if status == http.StatusServiceUnavailable {
		w.Header().Set("Retry-After", "1")
	}
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]any{"error": map[string]string{"code": code}})
}

// answerLimited refuses a call over a limit, and says when to try again.
func answerLimited(w http.ResponseWriter, refusal *mcp.Denial) {
	if meta, ok := refusal.Metadata.(map[string]any); ok {
		if seconds, ok := meta["retry_after_s"].(int); ok {
			w.Header().Set("Retry-After", strconv.Itoa(seconds))
		}
	}
	answer(w, http.StatusTooManyRequests, refusal.Code)
}

// Decode once, refusing encoded separators and ambiguous paths before joining.
func safePath(raw string) (string, bool) {
	lower := strings.ToLower(raw)
	path, err := url.PathUnescape(raw)
	if strings.Contains(lower, "%2f") || strings.Contains(lower, "%5c") || err != nil || !utf8.ValidString(path) || !strings.HasPrefix(path, "/") || strings.Contains(path, "..") || strings.Contains(path, "//") || strings.ContainsAny(path, "%\\:?#;\r\n\x00") {
		return "", false
	}
	for _, c := range path {
		if c < 32 || c == 127 {
			return "", false
		}
	}
	for _, segment := range strings.Split(path, "/") {
		if segment == "." {
			return "", false
		}
	}
	return path, true
}

// Match every JSON spelling against the original bytes, without parsing away
// duplicate members, rounding numbers, or rewriting opaque vendor responses.
func responseHasCredential(body []byte, credential *credtemplate.Template, parts []credtemplate.Part) bool {
	if raw := string(body); credential.Scrub(raw) != raw {
		return true
	}
	for _, part := range parts {
		var pattern strings.Builder
		for _, r := range part.Value {
			quoted, _ := json.Marshal(string(r))
			alternatives := []string{regexp.QuoteMeta(string(r)), regexp.QuoteMeta(string(quoted[1 : len(quoted)-1]))}
			if r == '/' {
				alternatives = append(alternatives, regexp.QuoteMeta("\\/"))
			}
			var escaped strings.Builder
			for _, unit := range utf16.Encode([]rune{r}) {
				fmt.Fprintf(&escaped, `\\u(?i:%04x)`, unit)
			}
			pattern.WriteString("(?:" + strings.Join(append(alternatives, escaped.String()), "|") + ")")
		}
		match, err := regexp.Compile(pattern.String())
		if err != nil || match.Match(body) {
			return true
		}
	}
	return false
}

func cleanHeaders(input map[string]string) http.Header {
	h := http.Header{}
	for k, v := range input {
		h.Set(k, v)
	}
	for k, v := range input {
		if strings.EqualFold(k, "Connection") {
			for _, token := range strings.Split(v, ",") {
				h.Del(strings.TrimSpace(token))
			}
		}
	}
	for k := range h {
		name := strings.ToLower(k)
		if slices.Contains([]string{"authorization", "cookie", "host", "proxy-authorization", "proxy-authenticate", "connection", "proxy-connection", "keep-alive", "te", "trailer", "transfer-encoding", "upgrade", "content-length", "accept-encoding", "x-api-key", "api-key", "forwarded", "x-http-method-override", "x-method-override"}, name) || strings.HasPrefix(name, "x-forwarded-") || strings.HasPrefix(name, "x-agentcc-") || strings.HasPrefix(name, "x-omega-") {
			h.Del(k)
		}
	}
	return h
}

// Serve buffers both directions. No upstream header, URL or error is exposed.
func (h *Handler) Serve(w http.ResponseWriter, r *http.Request, id string) {
	p, auth, denied := h.resolve(r, id)
	if denied != nil {
		answer(w, denied.Status, denied.Code)
		return
	}
	if p.Validate() != nil {
		answer(w, 404, "proxy_not_available")
		return
	}
	raw, err := io.ReadAll(io.LimitReader(r.Body, limit(p.MaxRequestBytes)+(64<<10)+1))
	if err != nil {
		answer(w, 400, "proxy_invalid_request")
		return
	}
	if int64(len(raw)) > limit(p.MaxRequestBytes)+(64<<10) {
		answer(w, 413, "proxy_request_too_large")
		return
	}
	var in request
	decoder := json.NewDecoder(strings.NewReader(string(raw)))
	decoder.DisallowUnknownFields()
	if decoder.Decode(&in) != nil || decoder.Decode(new(any)) != io.EOF || !slices.Contains(p.AllowedMethods, in.Method) {
		answer(w, 400, "proxy_invalid_request")
		return
	}
	path, ok := safePath(in.Path)
	if !ok {
		answer(w, 400, "proxy_invalid_request")
		return
	}
	if int64(len(in.Body)) > limit(p.MaxRequestBytes) {
		answer(w, 413, "proxy_request_too_large")
		return
	}
	cleanedHeaders := cleanHeaders(in.Headers)

	// Before the certificate is used: a call that a limit refuses can be sent again
	// with it, unless it has run out or a later one was used since.
	var sent atomic.Bool
	if auth != nil && auth.Admit != nil {
		admitted, done, refusal := auth.Admit(r.Context())
		switch {
		case refusal != nil && refusal.HTTPStatus != 0: // no credential to send it with
			answer(w, refusal.HTTPStatus, refusal.Code)
			return
		case refusal != nil:
			answerLimited(w, refusal)
			return
		}
		defer func() { done(sent.Load()) }()
		auth = admitted
	}

	// Server-side effectClassifier is strictly authoritative. Untrusted client
	// effect-class headers may only escalate to EffectIrreversible, NEVER
	// downgrade a server classification or bypass FailClosedOnUnknown.
	var effect pcae.EffectClass
	if h.effectClassifier != nil {
		effect = h.effectClassifier(id, in.Method, path)
	}
	headerEffect, headerErr := pcae.ExtractEffectClassStrict(r)
	if headerErr != nil {
		answer(w, http.StatusForbidden, "pcae_header_invalid")
		return
	}
	if headerEffect == pcae.EffectIrreversible {
		effect = pcae.EffectIrreversible
	}
	needsProof := effect == pcae.EffectIrreversible ||
		(!effect.Valid() && h.pcaeGate != nil && h.pcaeGate.FailClosedOnUnknown)
	if needsProof {
		if h.pcaeGate == nil {
			answer(w, http.StatusForbidden, "pcae_verifier_unconfigured")
			return
		}
		// Resolve authenticated tenant strictly from server context (never untrusted headers).
		var authTenant string
		if keyID, ok := middleware.KeyIdentity(r.Context()); ok && strings.TrimSpace(keyID.OrgID) != "" {
			authTenant = strings.TrimSpace(keyID.OrgID)
		} else if auth != nil && strings.TrimSpace(auth.TenantID) != "" {
			authTenant = strings.TrimSpace(auth.TenantID)
		} else if h.tenantResolver != nil {
			authTenant = strings.TrimSpace(h.tenantResolver(r))
		}
		if authTenant == "" {
			answer(w, http.StatusForbidden, "pcae_tenant_unauthenticated")
			return
		}
		hdrTenant, hdrTenantErr := pcae.ExtractTenantIDStrict(r)
		if hdrTenantErr != nil {
			answer(w, http.StatusForbidden, "pcae_header_invalid")
			return
		}
		if hdrTenant != "" && hdrTenant != authTenant {
			answer(w, http.StatusForbidden, "pcae_tenant_mismatch")
			return
		}

		hdrStateRoot, hdrStateRootErr := pcae.ExtractStateRootStrict(r)
		if hdrStateRootErr != nil {
			answer(w, http.StatusForbidden, "pcae_header_invalid")
			return
		}
		stateRoot := hdrStateRoot
		if h.stateRootResolver != nil {
			resolvedRoot, rootErr := h.stateRootResolver(r, authTenant, id)
			resolvedRoot = strings.TrimSpace(resolvedRoot)
			if rootErr != nil || resolvedRoot == "" {
				answer(w, http.StatusForbidden, "pcae_state_root_unavailable")
				return
			}
			if hdrStateRoot != "" && hdrStateRoot != resolvedRoot {
				answer(w, http.StatusForbidden, "pcae_context_mismatch")
				return
			}
			stateRoot = resolvedRoot
		} else if h.pcaeGate.RequireStateRoot {
			// RequireStateRoot cannot be satisfied by an unverified client header alone.
			answer(w, http.StatusForbidden, "pcae_state_root_required")
			return
		}

		cert, certErr := pcae.ExtractCertificateFromRequest(r)
		if certErr != nil {
			answer(w, http.StatusForbidden, pcae.ErrorCode(certErr))
			return
		}
		actx := pcae.ActionContext{
			TenantID:      authTenant,
			ToolName:      id + ":" + in.Method + ":" + path,
			EffectClass:   pcae.EffectIrreversible,
			ActionDigest:  pcae.ComputeActionDigestWithHeaders(id, in.Method, path, in.Query, cleanedHeaders, in.Body),
			StateRootHash: stateRoot,
		}
		if err := h.pcaeGate.EnforceCall(actx, cert); err != nil {
			answer(w, http.StatusForbidden, pcae.ErrorCode(err))
			return
		}
		w.Header().Set(pcae.HeaderVerified, "true")
	}
	base, err := url.Parse(p.BaseURL)
	if err != nil {
		answer(w, 400, "proxy_invalid_request")
		return
	}
	u := base.JoinPath((&url.URL{Path: path}).EscapedPath())
	q := url.Values{}
	for k, v := range in.Query {
		q.Set(k, v)
	}
	u.RawQuery = q.Encode()
	ctx, cancel := context.WithTimeout(r.Context(), 30*time.Second)
	defer cancel()
	if auth == nil {
		answer(w, 409, "connector_not_connected")
		return
	}
	if auth.Lifetime != nil {
		stop := context.AfterFunc(auth.Lifetime, cancel)
		defer stop()
	}
	valid := func() bool {
		if ctx.Err() != nil || (auth.Lifetime != nil && auth.Lifetime.Err() != nil) || (!auth.ExpiresAt.IsZero() && !time.Now().Before(auth.ExpiresAt)) {
			return false
		}
		return auth.Check == nil || auth.Check(ctx) == nil
	}
	if !valid() {
		answer(w, 409, "connector_not_connected")
		return
	}
	parts := []credtemplate.Part{}
	for name, values := range auth.Header {
		if len(values) != 1 || values[0] == "" {
			answer(w, 409, "connector_not_connected")
			return
		}
		value, prefix := values[0], ""
		if idx := strings.IndexByte(value, ' '); idx > 0 && idx <= 31 {
			rest := value[idx+1:]
			if len(rest) >= 8 {
				prefix = value[:idx+1]
				value = rest
				if eq := strings.IndexByte(value, '='); eq > 0 && eq <= 16 && len(value)-eq-1 >= 8 && !strings.ContainsAny(value[:eq], " \t") {
					prefix += value[:eq+1]
					value = value[eq+1:]
				}
			}
		} else if eq := strings.IndexByte(value, '='); eq > 0 && eq <= 16 && len(value)-eq-1 >= 8 && !strings.ContainsAny(value[:eq], " \t") {
			prefix = value[:eq+1]
			value = value[eq+1:]
		}
		parts = append(parts, credtemplate.Part{In: credtemplate.InHeader, Name: name, Value: value, Prefix: prefix})
	}
	if len(parts) == 0 {
		answer(w, 409, "connector_not_connected")
		return
	}
	credential, err := credtemplate.Compile(p.BaseURL, parts...)
	if err != nil {
		answer(w, 409, "connector_not_connected")
		return
	}
	// Sent from the moment there is a connection to the vendor, TLS included. It can
	// answer before it has the body, or refuse headers that are too long while they
	// are still being written, and net/http reports neither as written.
	sending := httptrace.WithClientTrace(ctx, &httptrace.ClientTrace{GotConn: func(httptrace.GotConnInfo) { sent.Store(true) }})
	upstream, err := http.NewRequestWithContext(sending, in.Method, u.String(), strings.NewReader(string(in.Body)))
	if err != nil {
		answer(w, 400, "proxy_invalid_request")
		return
	}
	if upstream.URL.Scheme != base.Scheme || upstream.URL.Host != base.Host || upstream.URL.User != nil || upstream.URL.Opaque != "" || !strings.HasPrefix(upstream.URL.Path, strings.TrimRight(base.Path, "/")+"/") {
		answer(w, 400, "proxy_invalid_request")
		return
	}
	upstream.Header = cleanedHeaders
	client := &http.Client{Transport: credential.RoundTripper(h.transport), CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	if !valid() {
		answer(w, 409, "connector_not_connected")
		return
	}
	resp, err := client.Do(upstream)
	if err != nil {
		answer(w, 502, "proxy_upstream_failed")
		return
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 600 || resp.StatusCode/100 == 3 || resp.Header.Get("Content-Encoding") != "" {
		answer(w, 502, "proxy_upstream_failed")
		return
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, limit(p.MaxResponseBytes)+1))
	if !valid() {
		answer(w, 409, "connector_not_connected")
		return
	}
	if err != nil || int64(len(body)) > limit(p.MaxResponseBytes) {
		answer(w, 502, "proxy_response_too_large")
		return
	}
	leaks := false
	answers.InTurn(ctx, len(body), func() { leaks = responseHasCredential(body, credential, parts) })
	if leaks {
		answer(w, 502, "proxy_upstream_failed")
		return
	}
	if !valid() { // the search can wait for its turn
		answer(w, 409, "connector_not_connected")
		return
	}
	w.Header().Set("Content-Type", "application/octet-stream")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(resp.StatusCode)
	_, _ = w.Write(body)
}

package middleware

import (
	"bufio"
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"log/slog"
	"net"
	"net/http"
	"os"
	"sort"
	"strings"
	"sync"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// InternalServiceAuth is startup-only operator configuration. It is deliberately
// separate from KeyStore and tenant config: no key/admin API can grant this
// authority. Changing a digest or the optional single-org binding needs a restart.
// Neither digest nor the presented credential is attached to request metadata.
type InternalServiceAuth struct {
	enabled bool
	digests [2][sha256.Size]byte
	present [2]int
	org     string
	tenants *tenant.Store
}

// NewInternalServiceAuth reads only operator environment variables. Empty addr
// disables acceptance, but configured digests are still recognized and refused
// on every public/admin route, even if ordinary request authentication is off.
func NewInternalServiceAuth(addr string, tenants *tenant.Store) (*InternalServiceAuth, error) {
	a := &InternalServiceAuth{enabled: addr != "", tenants: tenants, org: os.Getenv("AGENTCC_INTERNAL_SERVICE_ORG")}
	for i, name := range []string{"AGENTCC_INTERNAL_SERVICE_TOKEN_SHA256", "AGENTCC_INTERNAL_SERVICE_TOKEN_SHA256_NEXT"} {
		raw := os.Getenv(name)
		if raw == "" {
			continue
		}
		if len(raw) != sha256.Size*2 || strings.ToLower(raw) != raw {
			return nil, errors.New("internal service digest must be 64 lowercase hex characters")
		}
		decoded, err := hex.DecodeString(raw)
		if err != nil {
			return nil, errors.New("internal service digest must be 64 lowercase hex characters")
		}
		copy(a.digests[i][:], decoded)
		a.present[i] = 1
	}
	if a.org != "" && !validServiceID(a.org) {
		return nil, errors.New("internal service org binding is invalid")
	}
	return a, nil
}

// Both slots are compared on every lookup, including an unset slot. No key
// material is echoed in a parsing error or passed through to KeyStore.
func (a *InternalServiceAuth) match(raw string) int {
	sum := sha256.Sum256([]byte(raw))
	primary := subtle.ConstantTimeCompare(sum[:], a.digests[0][:]) & a.present[0]
	next := subtle.ConstantTimeCompare(sum[:], a.digests[1][:]) & a.present[1]
	return primary + (1-primary)*next*2
}

type internalListenerContextKey struct{}
type internalServiceAttemptKey struct{}
type internalServicePrincipalKey struct{}

type internalServicePrincipal struct {
	org, workspace string
}

type internalServiceAttempt struct {
	mu        sync.Mutex
	org       string
	workspace string
	mode      string
	model     string
	slot      string
	outcome   string
	bearer    bool
	redact    func(string) string
}

// InternalServiceListener marks the handler mounted ONLY on the dedicated
// listener. Network headers, the Host header and forwarded IPs never set it.
func InternalServiceListener(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ctx := context.WithValue(r.Context(), internalListenerContextKey{}, true)
		next.ServeHTTP(w, r.WithContext(ctx))
	})
}

// IsInternalListener reports whether the request arrived on the dedicated
// internal listener (InternalServiceListener).
func IsInternalListener(ctx context.Context) bool {
	if ctx == nil {
		return false
	}
	internal, _ := ctx.Value(internalListenerContextKey{}).(bool)
	return internal
}

// Observe authenticates outside RequestID so public ingress always returns 401
// and even a request-header parsing refusal is audited. It precedes CORS too. Raw credentials are removed before any downstream reader sees
// them; only the private in-process attempt crosses that boundary.
func (a *InternalServiceAuth) Observe(next http.Handler) http.Handler {
	if a.present == [2]int{} {
		return next
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var raw string
		var matchedCredentials []string
		slot := 0
		for _, value := range r.Header.Values("Authorization") {
			parts := strings.Fields(value)
			if len(parts) == 2 && (strings.EqualFold(parts[0], "Bearer") || strings.EqualFold(parts[0], "Token")) {
				if matched := a.match(parts[1]); matched != 0 {
					raw, slot = parts[1], matched
					matchedCredentials = append(matchedCredentials, parts[1])
				}
			}
		}
		for _, name := range []string{"x-api-key", "x-goog-api-key"} {
			for _, value := range r.Header.Values(name) {
				if matched := a.match(value); value != "" && matched != 0 {
					raw, slot = value, matched
					matchedCredentials = append(matchedCredentials, value)
				}
			}
		}
		for _, name := range []string{"key", "api_key"} {
			for _, value := range r.URL.Query()[name] {
				if matched := a.match(value); value != "" && matched != 0 {
					raw, slot = value, matched
					matchedCredentials = append(matchedCredentials, value)
				}
			}
		}
		if slot == 0 {
			next.ServeHTTP(w, r)
			return
		}
		for i, present := range a.present {
			if present != 0 {
				matchedCredentials = append(matchedCredentials, hex.EncodeToString(a.digests[i][:]))
			}
		}
		// Longest first, in one pass: a rotation credential may contain another
		// credential, and replacement text must never be rescanned as a secret.
		sort.Slice(matchedCredentials, func(i, j int) bool { return len(matchedCredentials[i]) > len(matchedCredentials[j]) })
		pairs := make([]string, 0, 2*len(matchedCredentials))
		for _, credential := range matchedCredentials {
			pairs = append(pairs, credential, "[redacted]")
		}
		replacer := strings.NewReplacer(pairs...)
		redact := func(value string) string {
			value = replacer.Replace(value)
			if len(value) > 256 {
				return "[invalid]"
			}
			return value
		}
		attempt := &internalServiceAttempt{
			org:       redact(r.Header.Get("X-Org-Id")),
			workspace: redact(r.Header.Get("X-Workspace-Id")),
			mode:      redact(r.Header.Get("x-agentcc-billing-mode")),
			slot:      "primary",
			redact:    redact,
			bearer: len(r.Header.Values("Authorization")) == 1 && r.Header.Get("Authorization") == "Bearer "+raw &&
				len(r.Header.Values("x-api-key")) == 0 && len(r.Header.Values("x-goog-api-key")) == 0 &&
				len(r.URL.Query()["key"]) == 0 && len(r.URL.Query()["api_key"]) == 0,
		}
		if slot == 2 {
			attempt.slot = "next"
		}
		ctx := context.WithValue(r.Context(), internalServiceAttemptKey{}, attempt)
		r = r.Clone(ctx)
		r.Header.Del("Authorization")
		r.Header.Del("x-api-key")
		r.Header.Del("x-goog-api-key")
		query := r.URL.Query()
		query.Del("key")
		query.Del("api_key")
		r.URL.RawQuery = query.Encode()
		meter := &internalServiceWriter{ResponseWriter: w, redact: redact, attempt: attempt}
		defer func() {
			meter.finish()
			attempt.mu.Lock()
			defer attempt.mu.Unlock()
			outcome := attempt.outcome
			if outcome == "" {
				outcome = "accepted"
				switch {
				case errors.Is(r.Context().Err(), context.Canceled):
					outcome = "cancelled"
				case r.Context().Err() != nil || meter.status >= 500:
					outcome = "failed"
				case meter.status >= 400:
					outcome = "refused"
				case meter.status == 0:
					outcome = "aborted"
				}
			}
			slog.Info("internal_service_request", "service_key_id", "internal-service", "digest_slot", attempt.slot,
				"org", attempt.org, "workspace", attempt.workspace, "request_id", w.Header().Get("x-agentcc-request-id"),
				"model", attempt.model, "billing_mode", attempt.mode, "outcome", outcome, "status", meter.status)
		}()
		// Refusals before RequestID still have a fresh gateway-owned id. On
		// an admitted call RequestID replaces it with the inference call id.
		w.Header().Set("x-agentcc-request-id", NewID())
		a.Authenticate(next).ServeHTTP(meter, r)
	})
}

// Authenticate refuses before a handler can reserve credit or choose a provider.
// This identity is Future AGI's own cloud service credential only, on the
// dedicated listener; it is never a customer key. A customer key bills the org
// it is bound to (KeyAuthScoped refuses a different X-Org-Id). Here X-Org-Id
// chooses the org, unless AGENTCC_INTERNAL_SERVICE_ORG binds it, in which case
// any other value is refused.
// Workspace is an opaque, syntax-checked audit label: OrgConfig has no workspace
// registry. It is not a workspace ownership grant (tenant/config.go:14-44).
func (a *InternalServiceAuth) Authenticate(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if IsInternalService(r.Context()) {
			next.ServeHTTP(w, r)
			return
		}
		attempt, ok := r.Context().Value(internalServiceAttemptKey{}).(*internalServiceAttempt)
		if !ok {
			next.ServeHTTP(w, r)
			return
		}
		internal, _ := r.Context().Value(internalListenerContextKey{}).(bool)
		if !a.enabled || !internal || !attempt.bearer {
			refuseInternalService(w, attempt, http.StatusUnauthorized, "internal_service_unauthorized")
			return
		}
		// Only managed inference (chat, Messages, native Jev System One) and
		// the org-scoped eligibility handler accept this identity. This is an
		// allowlist, not route registration.
		eligibilityOrg, eligibility := internalServiceEligibilityOrg(r.URL.Path)
		if r.Method != http.MethodPost || (r.URL.Path != "/v1/chat/completions" && r.URL.Path != "/v1/messages" && r.URL.Path != "/v1/systemone" && !eligibility) {
			refuseInternalService(w, attempt, http.StatusUnauthorized, "internal_service_unauthorized")
			return
		}
		org := r.Header.Get("X-Org-Id")
		if len(r.Header.Values("X-Org-Id")) != 1 || !validServiceID(org) {
			refuseInternalService(w, attempt, http.StatusForbidden, "internal_service_org_invalid")
			return
		}
		if (a.org != "" && a.org != org) || (eligibility && eligibilityOrg != org) {
			refuseInternalService(w, attempt, http.StatusForbidden, "internal_service_org_mismatch")
			return
		}
		var orgConfig *tenant.OrgConfig
		if a.tenants != nil {
			orgConfig = a.tenants.Get(org)
		}
		if orgConfig == nil {
			refuseInternalService(w, attempt, http.StatusForbidden, "internal_service_org_unknown")
			return
		}
		if !orgConfig.ManagedModelsEnabled() {
			refuseInternalService(w, attempt, http.StatusForbidden, "managed_not_enabled")
			return
		}
		workspace := r.Header.Get("X-Workspace-Id")
		if len(r.Header.Values("X-Workspace-Id")) > 1 || (workspace != "" && (!validServiceID(workspace) || attempt.redact(workspace) != workspace)) {
			refuseInternalService(w, attempt, http.StatusForbidden, "internal_service_workspace_invalid")
			return
		}
		if len(r.Header.Values("x-agentcc-billing-mode")) != 1 || r.Header.Get("x-agentcc-billing-mode") != models.BillingModeManaged {
			refuseInternalService(w, attempt, http.StatusForbidden, "billing_mode_restricted")
			return
		}
		ctx := context.WithValue(r.Context(), internalServicePrincipalKey{}, internalServicePrincipal{org: org, workspace: workspace})
		ctx = withKeyIdentity(ctx, auth.Identity{KeyID: "internal-service", OrgID: org})
		next.ServeHTTP(w, r.WithContext(ctx))
	})
}

func refuseInternalService(w http.ResponseWriter, attempt *internalServiceAttempt, status int, code string) {
	w.Header().Set(models.HeaderDispatched, "false")
	attempt.mu.Lock()
	attempt.outcome = code
	attempt.mu.Unlock()
	models.WriteError(w, &models.APIError{Status: status, Type: models.ErrTypePermission, Code: code, Message: "Internal service request refused"})
}

func validServiceID(value string) bool {
	if value == "" || len(value) > 128 {
		return false
	}
	for i, c := range []byte(value) {
		if (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || (i > 0 && (c == '-' || c == '_')) {
			continue
		}
		return false
	}
	return true
}

// IsInternalService is true only after the listener, digest, org and mode gates.
func IsInternalService(ctx context.Context) bool {
	_, ok := ctx.Value(internalServicePrincipalKey{}).(internalServicePrincipal)
	return ok
}

// InternalServiceOrg returns only the org authenticated on the internal
// listener. Eligibility authorization must use this, never read the header again.
func InternalServiceOrg(ctx context.Context) (string, bool) {
	principal, ok := ctx.Value(internalServicePrincipalKey{}).(internalServicePrincipal)
	return principal.org, ok
}

func internalServiceEligibilityOrg(path string) (string, bool) {
	org, ok := strings.CutPrefix(path, "/-/orgs/")
	if !ok {
		return "", false
	}
	org, ok = strings.CutSuffix(org, "/managed/eligibility")
	return org, ok && validServiceID(org)
}

// ApplyInternalServiceIdentity seeds routing before the auth plugin, and the
// plugin repeats it before credits. It neither grants platform-funded billing
// nor the key_type=internal privilege that bypasses org-provider restrictions.
func ApplyInternalServiceIdentity(ctx context.Context, rc *models.RequestContext) bool {
	principal, ok := ctx.Value(internalServicePrincipalKey{}).(internalServicePrincipal)
	if !ok {
		return false
	}
	if rc.Metadata == nil {
		rc.Metadata = make(map[string]string)
	}
	for _, name := range auth.AuthorityMetadataKeys() {
		delete(rc.Metadata, "key_"+name)
	}
	rc.Metadata["auth_key_id"] = "internal-service"
	rc.Metadata["auth_key_name"] = "internal-service"
	rc.Metadata["auth_type"] = "internal_service"
	rc.Metadata["auth_key_owner"] = ""
	rc.Metadata["key_type"] = "byok"
	rc.Metadata["key_org_id"] = principal.org
	rc.Metadata["org_id"] = principal.org
	rc.Metadata["key_workspace_id"] = principal.workspace
	firstApplication := rc.InternalService == nil
	rc.InternalService = &models.InternalServiceIdentity{OrgID: principal.org, WorkspaceID: principal.workspace}
	rc.Metadata["request_origin"] = rc.RequestOrigin()
	delete(rc.Metadata, models.MetadataKeyBilling)
	delete(rc.Metadata, "authorization")
	rc.Billing.ModeRestriction = models.BillingModeManaged
	if attempt, ok := ctx.Value(internalServiceAttemptKey{}).(*internalServiceAttempt); ok {
		attempt.mu.Lock()
		attempt.model = attempt.redact(rc.Model)
		attempt.mu.Unlock()
		if firstApplication {
			// Runs before pool release, after stream post-plugins have recorded
			// AnswerRefused/call_end. HTTP 200 alone is not stream success.
			rc.AddFinalizer(func() { attempt.recordTerminalOutcome(ctx, rc) })
		}
	}
	return true
}

func (a *internalServiceAttempt) recordTerminalOutcome(ctx context.Context, rc *models.RequestContext) {
	outcome := ""
	switch {
	case rc.Flags.AnswerRefused:
		outcome = "refused"
	case rc.Metadata["call_end"] == "client_cancelled" || errors.Is(ctx.Err(), context.Canceled):
		outcome = "cancelled"
	case rc.Metadata["call_end"] != "" || ctx.Err() != nil:
		outcome = "failed"
	case len(rc.Errors) > 0 && rc.Response == nil:
		var apiErr *models.APIError
		err := rc.Errors[len(rc.Errors)-1]
		switch {
		case errors.Is(err, context.Canceled):
			outcome = "cancelled"
		case errors.As(err, &apiErr) && apiErr.Status >= 400 && apiErr.Status < 500:
			outcome = "refused"
		default:
			outcome = "failed"
		}
	}
	if outcome != "" {
		a.mu.Lock()
		a.outcome = outcome
		a.mu.Unlock()
	}
}

func (a *internalServiceAttempt) noteOutcome(outcome string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.outcome == "" {
		a.outcome = outcome
	}
}

type internalServiceWriter struct {
	http.ResponseWriter
	status         int
	refusalWritten bool
	redact         func(string) string
	attempt        *internalServiceAttempt
	pending        []byte
}

func (w *internalServiceWriter) WriteHeader(status int) {
	if status >= 200 && w.status == 0 {
		w.status = status
		if status >= 400 {
			w.Header().Del("Content-Length")
			w.Header().Set("Content-Type", "application/json")
		}
	}
	w.ResponseWriter.WriteHeader(status)
}

func (w *internalServiceWriter) Write(data []byte) (int, error) {
	if w.status == 0 {
		w.WriteHeader(http.StatusOK)
	}
	if w.status >= 400 {
		if w.refusalWritten {
			return len(data), nil
		}
		w.refusalWritten = true
		var envelope struct {
			Error struct {
				Code string `json:"code"`
			} `json:"error"`
		}
		_ = json.Unmarshal(data, &envelope)
		code := envelope.Error.Code
		if !validServiceID(code) || (w.redact != nil && w.redact(code) != code) {
			code = "internal_service_refused"
		}
		// Keep the exact status/code contract used by managed callers, but
		// never expose a route-policy message, model name or error metadata.
		body, _ := json.Marshal(map[string]any{"error": map[string]string{
			"code": code, "type": models.ErrTypePermission, "message": "Internal service request refused",
		}})
		_, err := w.ResponseWriter.Write(body)
		return len(data), err
	}
	if strings.HasPrefix(w.Header().Get("Content-Type"), "text/event-stream") {
		return w.writeSSE(data)
	}
	return w.ResponseWriter.Write(data)
}

func (w *internalServiceWriter) Flush() {
	_ = w.FlushError()
}

func (w *internalServiceWriter) FlushError() error {
	if w.status == 0 {
		w.WriteHeader(http.StatusOK)
	}
	return http.NewResponseController(w.ResponseWriter).Flush()
}

func (w *internalServiceWriter) Unwrap() http.ResponseWriter { return w.ResponseWriter }

func (w *internalServiceWriter) Hijack() (net.Conn, *bufio.ReadWriter, error) {
	w.status = http.StatusSwitchingProtocols
	return http.NewResponseController(w.ResponseWriter).Hijack()
}

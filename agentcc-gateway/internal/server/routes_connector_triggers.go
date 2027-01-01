package server

import (
	"bytes"
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"

	ct "github.com/futureagi/agentcc-gateway/internal/connectortriggers"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/ipacl"
)

// Supplied by the control plane, never inferred from upstream MCP credentials.
// ResolveEndpoint must freshly authorize the active org/account/key epoch and
// return its cited vendor descriptor and dedicated vendor verification key.
// AdminScope runs AFTER admin auth and must authorize the actor/agent/connection;
// for connector discovery Agent is empty. It must not trust public actor headers.
// ConnectedApps runs after admin auth and lists only what the org itself has
// connected, never a person's own connection.
// Organizations includes orgs with queued jobs even after connection revocation.
type ConnectorTriggerControlPlane interface {
	ct.BindingResolver
	ct.SigningKeys
	ResolveEndpoint(context.Context, string) (ct.Endpoint, ct.Vendor, []byte, error)
	AdminScope(context.Context, *http.Request, string, string, string) (ct.Scope, error)
	ConnectedApps(context.Context, *http.Request, string) ([]ct.ConnectedApp, error)
	Organizations(context.Context) ([]string, error)
	ConnectorWebhookSetup
}

// everyConnector asks the events route for all connected apps of the org. No
// connection can have this id: an id starts with a letter or a digit.
const everyConnector = "-"

// SetConnectorTriggers is startup-only, before serving requests.
func (s *Server) SetConnectorTriggers(service *ct.Service, control ConnectorTriggerControlPlane) {
	s.connectorTriggers, s.triggerControlPlane = service, control
}
func (s *Server) ConnectorTriggers() *ct.Service { return s.connectorTriggers }
func triggerReply(w http.ResponseWriter, status int, body any, err error) {
	if err != nil {
		code := "trigger_unavailable"
		status = 503
		var e *ct.Error
		known := map[string]int{
			"trigger_unavailable": 503, "trigger_queue_full": 503, "trigger_not_found": 404, "trigger_not_available": 404,
			"connector_not_connected": 409, "binding_changed": 409, "trigger_conflict": 409, "event_conflict": 409, "trigger_disabled": 409, "delivery_not_kept": 409,
			"invalid_body": 400, "event_unknown": 400, "filter_invalid": 400, "event_invalid": 400, "cursor_invalid": 400, "invalid_json": 400,
			"webhook_secret_vendor_issued": 409, "webhook_secret_invalid": 400,
			"body_too_large": 413, "content_encoding_unsupported": 415, "content_type_unsupported": 415, "signature_invalid": 401, "trigger_limit_reached": 429, "trigger_rate_limited": 429,
		}
		if errors.As(err, &e) && known[e.Code] == e.Status && e.Status != 0 {
			status, code = e.Status, e.Code
		}
		apiErr := &models.APIError{Status: status, Type: models.ErrTypeInvalidRequest, Code: code, Message: "Connector trigger request refused"}
		if status == http.StatusUnauthorized {
			// A vendor webhook is not a gateway-key client: the refusal must not
			// advertise a bearer challenge that WriteError adds to every 401.
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(status)
			_ = json.NewEncoder(w).Encode(models.ErrorResponse{Error: models.ErrorDetail{Message: apiErr.Message, Type: apiErr.Type, Code: apiErr.Code}})
			return
		}
		models.WriteError(w, apiErr)
		return
	}
	if status == 204 {
		w.WriteHeader(status)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(body)
}
func triggerRefusal(w http.ResponseWriter, status int, code string) {
	triggerReply(w, status, nil, &ct.Error{Status: status, Code: code})
}
func triggerEndpointID(r *http.Request) string {
	const prefix = "/v1/connectors/triggers/"
	if r.Method != http.MethodPost || r.URL.IsAbs() || r.URL.Host != "" || r.URL.Opaque != "" || r.URL.RawPath != "" || r.URL.EscapedPath() != r.URL.Path || !strings.HasPrefix(r.URL.Path, prefix) {
		return ""
	}
	id := strings.TrimPrefix(r.URL.Path, prefix)
	// Endpoints use crypto/rand.Text-style opaque base32 IDs (at least 128 bits).
	// Server slugs such as "proxy" must retain ordinary /v1 authentication.
	if len(id) < 26 || len(id) > 256 || strings.Trim(id, "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567") != "" {
		return ""
	}
	return id
}

// Only the exact canonical POST bypasses key/license/runtime-token auth. Keep
// request IDs and recovery outside this dispatch; the callback gets its own IP
// resolver, ACL checks, bounded work and timeout instead of borrowing key gates.
func (s *Server) connectorTriggerDispatcher(next http.Handler, clientIPs *middleware.ClientIPResolver) http.Handler {
	ingress := middleware.TrustedClientIP(clientIPs)(middleware.TimeoutSkipping(10*time.Second, nil, nil)(http.HandlerFunc(s.connectorTriggerIngress)))
	slots := make(chan struct{}, 64)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if triggerEndpointID(r) != "" {
			// Global ACL precedes availability, queue admission and signature checks.
			// Resolve with the same trusted-proxy policy as the ingress handler.
			acl := ipacl.New(s.cfg.IPACL, nil)
			if err := acl.CheckClient(net.ParseIP(clientIPs.Resolve(r)), "", nil, r.Header.Get("X-Request-ID")); err != nil {
				models.WriteError(w, err)
				return
			}
			select {
			case slots <- struct{}{}:
				defer func() { <-slots }()
			default:
				triggerRefusal(w, 429, "trigger_rate_limited")
				return
			}
			ingress.ServeHTTP(w, r)
			return
		}
		next.ServeHTTP(w, r)
	})
}

type triggerBudgetEntry struct {
	second int64
	count  int
}
type triggerIngressBudget struct {
	mu      sync.Mutex
	entries map[string]triggerBudgetEntry
}

func (b *triggerIngressBudget) allow(key string, limit int, now time.Time) bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	second := now.Unix()
	if b.entries == nil {
		b.entries = map[string]triggerBudgetEntry{}
	}
	e := b.entries[key]
	if e.second != second {
		e = triggerBudgetEntry{second: second}
	}
	if e.count >= limit {
		return false
	}
	if len(b.entries) >= 4096 {
		for k, v := range b.entries {
			if v.second != second {
				delete(b.entries, k)
			}
		}
		if _, ok := b.entries[key]; !ok && len(b.entries) >= 4096 {
			return false
		}
	}
	e.count++
	b.entries[key] = e
	return true
}
func (s *Server) connectorTriggerIngress(w http.ResponseWriter, r *http.Request) {
	id := triggerEndpointID(r)
	if id == "" {
		triggerRefusal(w, 404, "trigger_not_found")
		return
	}
	if deadline, ok := r.Context().Deadline(); ok {
		controller := http.NewResponseController(w)
		_ = controller.SetReadDeadline(deadline)
		defer controller.SetReadDeadline(time.Time{})
	}
	if s.connectorTriggers == nil {
		triggerRefusal(w, 404, "trigger_not_available")
		return
	}
	if s.triggerControlPlane == nil {
		triggerRefusal(w, 503, "trigger_unavailable")
		return
	}
	ip := middleware.ClientIP(r)
	acl := ipacl.New(s.cfg.IPACL, s.TenantStore)
	if err := acl.CheckClient(net.ParseIP(ip), "", nil, r.Header.Get("X-Request-ID")); err != nil {
		models.WriteError(w, err)
		return
	}
	now := time.Now()
	if !s.triggerBudget.allow("global", 1000, now) || !s.triggerBudget.allow("ip:"+ip, 20, now) || !s.triggerBudget.allow("endpoint:"+id, 100, now) {
		triggerRefusal(w, 429, "trigger_rate_limited")
		return
	}
	ep, vendor, key, err := s.triggerControlPlane.ResolveEndpoint(r.Context(), id)
	if err != nil {
		triggerReply(w, 0, nil, err)
		return
	}
	vendor = s.triggerVendorURL(vendor)
	if ep.ID != id || ep.Org == "" || ep.Account == "" || ep.KeyEpoch == "" || ep.ProviderID == "" || ep.Event != vendor.Event {
		triggerRefusal(w, 503, "trigger_unavailable")
		return
	}
	if err := acl.CheckClient(net.ParseIP(ip), ep.Org, nil, r.Header.Get("X-Request-ID")); err != nil {
		models.WriteError(w, err)
		return
	}
	event, err := ct.ReadVerifiedEvent(w, r, vendor, key, ep.ConnectorID, time.Now)
	if err != nil {
		triggerReply(w, 0, nil, err)
		return
	}
	if !s.triggerBudget.allow("org:"+ep.Org, 100, time.Now()) {
		triggerRefusal(w, 429, "trigger_rate_limited")
		return
	}
	fresh, descriptor, signingKey, err := s.triggerControlPlane.ResolveEndpoint(r.Context(), id)
	if err != nil {
		triggerReply(w, 0, nil, err)
		return
	}
	descriptor = s.triggerVendorURL(descriptor)
	if fresh != ep || descriptor != vendor || !bytes.Equal(signingKey, key) {
		triggerRefusal(w, 404, "trigger_not_found")
		return
	}
	if event.Challenge != "" {
		w.Header().Set("X-Content-Type-Options", "nosniff")
		triggerReply(w, 200, map[string]string{"challenge": event.Challenge}, nil)
		return
	}
	_, _, err = s.connectorTriggers.Accept(r.Context(), ep, event)
	triggerReply(w, 202, map[string]bool{"accepted": true}, err)
}

// triggerVendorURL gives URL-signing vendors the configured public base URL,
// replacing anything the control plane sent; empty config fails closed (503).
func (s *Server) triggerVendorURL(v ct.Vendor) ct.Vendor {
	if v.Format == "twilio-sha1" {
		v.PublicURL = s.cfg.Server.ConnectorTriggerPublicURL
	}
	return v
}

func (s *Server) registerConnectorTriggerRoutes(router *Router) {
	router.Handle("POST", "/v1/connectors/triggers/{endpointId}", s.connectorTriggerIngress)
	base := "/-/orgs/{orgId}/agents/{agentId}/triggers"
	for _, route := range []struct{ method, suffix, action string }{{"GET", "", "list"}, {"POST", "", "create"}, {"GET", "/{id}", "get"}, {"PATCH", "/{id}", "patch"}, {"DELETE", "/{id}", "delete"}, {"GET", "/{id}/deliveries", "deliveries"}, {"POST", "/{id}/deliveries/{deliveryId}/redrive", "redrive"}, {"POST", "/{id}/test", "test"}} {
		router.Handle(route.method, base+route.suffix, s.connectorTriggerAdmin(route.action))
	}
	router.Handle("GET", "/-/orgs/{orgId}/connectors/{connectorId}/trigger-events", s.connectorTriggerAdmin("events"))
	s.registerConnectorWebhookSetupRoutes(router)
}

// checkTriggerAdminAuth grants only the connector trigger admin route scope.
func (s *Server) checkTriggerAdminAuth(w http.ResponseWriter, r *http.Request) bool {
	header := r.Header.Get("Authorization")
	if _, ok := s.matchAdminBearer(header); ok {
		slog.Info("connector trigger authentication", "credential_class", "admin")
		return true
	}
	admin := s.currentConfig().Admin
	if token, ok := strings.CutPrefix(header, "Bearer "); ok && token != "" {
		sum := sha256.Sum256([]byte(token))
		digest := []byte(hex.EncodeToString(sum[:]))
		current := subtle.ConstantTimeCompare(digest, []byte(admin.TriggerAdminTokenSHA256))
		next := subtle.ConstantTimeCompare(digest, []byte(admin.TriggerAdminTokenSHA256Next))
		if current|next == 1 {
			slog.Info("connector trigger authentication", "credential_class", "trigger-admin")
			return true
		}
	}
	// Preserve the existing unauthorized/unconfigured response bodies.
	return s.checkAdminAuth(w, r)
}

func (s *Server) connectorTriggerAdmin(action string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if !s.checkTriggerAdminAuth(w, r) {
			return
		}
		if s.connectorTriggers == nil {
			triggerRefusal(w, 404, "trigger_not_available")
			return
		}
		if s.triggerControlPlane == nil || s.connectorTriggers.Resolver == nil || s.connectorTriggers.Codec == nil {
			triggerRefusal(w, 503, "trigger_unavailable")
			return
		}
		q := r.URL.Query()
		org, agent, connector := q.Get("orgId"), q.Get("agentId"), ""
		if action == "events" {
			agent, connector = "", q.Get("connectorId")
			if connector == everyConnector {
				apps, err := s.triggerControlPlane.ConnectedApps(r.Context(), r, org)
				triggerReply(w, 200, apps, err)
				return
			}
		}
		scope, err := s.triggerControlPlane.AdminScope(r.Context(), r, org, agent, connector)
		if err != nil {
			triggerReply(w, 0, nil, err)
			return
		}
		if scope.Org != org || scope.Agent != agent {
			triggerRefusal(w, 404, "trigger_not_found")
			return
		}
		var raw []byte
		if r.Method == "POST" || r.Method == "PATCH" {
			raw, err = io.ReadAll(http.MaxBytesReader(w, r.Body, 16384))
			if err != nil {
				var capError *http.MaxBytesError
				if errors.As(err, &capError) {
					triggerRefusal(w, 413, "body_too_large")
				} else {
					triggerRefusal(w, 400, "invalid_body")
				}
				return
			}
		}
		service, id, ctx := s.connectorTriggers, q.Get("id"), r.Context()
		var body any
		status := 200
		switch action {
		case "events":
			body, err = service.Events(ctx, scope, connector)
		case "list":
			body, err = service.List(ctx, scope)
		case "create":
			status = 201
			body, err = service.Create(ctx, scope, raw)
		case "get":
			body, err = service.Get(ctx, scope, id)
		case "patch":
			body, err = service.Patch(ctx, scope, id, raw)
		case "delete":
			status = 204
			err = service.Delete(ctx, scope, id)
		case "deliveries":
			limit := 0
			if q.Has("limit") {
				limit, err = strconv.Atoi(q.Get("limit"))
				if err != nil || limit < 1 || limit > 50 {
					triggerRefusal(w, 400, "cursor_invalid")
					return
				}
			}
			body, err = service.Deliveries(ctx, scope, id, q.Get("cursor"), limit)
		case "test":
			if text := strings.TrimSpace(string(raw)); text != "" && text != "{}" {
				triggerRefusal(w, 400, "invalid_body")
				return
			}
			var deliveryID string
			deliveryID, err = service.Test(ctx, scope, id)
			status, body = 202, map[string]string{"deliveryId": deliveryID}
		case "redrive":
			// The control plane says for whom it asks; nobody else can call this.
			var request struct {
				By string `json:"by"`
			}
			if text := strings.TrimSpace(string(raw)); text != "" {
				d := json.NewDecoder(strings.NewReader(text))
				d.DisallowUnknownFields()
				if d.Decode(&request) != nil || d.More() {
					triggerRefusal(w, 400, "invalid_body")
					return
				}
			}
			deliveryID := q.Get("deliveryId")
			err = service.SendAgain(ctx, scope, id, deliveryID, request.By)
			status, body = 202, map[string]string{"deliveryId": deliveryID}
		}
		triggerReply(w, status, body, err)
	}
}

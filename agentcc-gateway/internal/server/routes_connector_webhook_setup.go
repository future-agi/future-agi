package server

import (
	"context"
	"encoding/json"
	"log/slog"
	"net/http"
	"strings"

	ct "github.com/futureagi/agentcc-gateway/internal/connectortriggers"
)

// ConnectorWebhookSetup is the part of the control plane with which a person
// registers the webhooks of a connection at its vendor. Scope comes from
// AdminScope, so a personal connection needs a signed actor.
type ConnectorWebhookSetup interface {
	WebhookSetup(ctx context.Context, scope ct.Scope, connector string) (ct.WebhookSetup, error)
	RevealWebhookSecret(ctx context.Context, scope ct.Scope, connector, event string) (ct.WebhookSecret, ct.Endpoint, error)
	RotateWebhookSecret(ctx context.Context, scope ct.Scope, connector, event string) (ct.WebhookSecret, ct.Endpoint, error)
	SetVendorWebhookSecret(ctx context.Context, scope ct.Scope, connector, event, secret string) (ct.Endpoint, error)
	ClearVendorWebhookSecret(ctx context.Context, scope ct.Scope, connector, event string) (ct.Endpoint, error)
	ForgetWebhookSecrets(ctx context.Context, org, connector, owner string) error
}

func (s *Server) registerConnectorWebhookSetupRoutes(router *Router) {
	base := "/-/orgs/{orgId}/connectors/{connectorId}/webhook-setup"
	for _, route := range []struct{ method, suffix, action string }{
		{"GET", "", "read"}, {"POST", "/reveal", "reveal"}, {"POST", "/rotate", "rotate"},
		{"PUT", "/vendor-secret", "set"}, {"POST", "/vendor-secret/clear", "clear"},
	} {
		router.Handle(route.method, base+route.suffix, s.connectorWebhookSetup(route.action))
	}
}

// connectorWebhookSetup answers with the setup, which holds no secret, except
// for reveal and rotate, which answer with the generated secret alone.
func (s *Server) connectorWebhookSetup(action string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		// The trigger-admin token manages triggers. It does not reach secrets.
		if !s.checkAdminAuth(w, r) {
			return
		}
		if s.connectorTriggers == nil {
			triggerRefusal(w, 404, "trigger_not_available")
			return
		}
		control := s.triggerControlPlane
		if control == nil {
			triggerRefusal(w, 503, "trigger_unavailable")
			return
		}
		q, ctx := r.URL.Query(), r.Context()
		org, connector := q.Get("orgId"), q.Get("connectorId")
		scope, err := control.AdminScope(ctx, r, org, "", connector)
		if err != nil {
			triggerReply(w, 0, nil, err)
			return
		}
		if scope.Org != org || scope.Agent != "" || connector == "" {
			triggerRefusal(w, 404, "trigger_not_found")
			return
		}
		var request struct {
			Event  string `json:"event"`
			Secret string `json:"secret"`
		}
		if action != "read" {
			d := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096))
			d.DisallowUnknownFields()
			if d.Decode(&request) != nil || d.More() || request.Event == "" || (action != "set" && request.Secret != "") {
				triggerRefusal(w, 400, "invalid_body")
				return
			}
		}
		var secret ct.WebhookSecret
		var ep ct.Endpoint
		switch action {
		case "reveal":
			secret, ep, err = control.RevealWebhookSecret(ctx, scope, connector, request.Event)
		case "rotate":
			secret, ep, err = control.RotateWebhookSecret(ctx, scope, connector, request.Event)
		case "set":
			ep, err = control.SetVendorWebhookSecret(ctx, scope, connector, request.Event, request.Secret)
		case "clear":
			ep, err = control.ClearVendorWebhookSecret(ctx, scope, connector, request.Event)
		}
		if err == nil && action != "read" {
			slog.Info("connector webhook secret", "action", action, "org", org, "connector", connector, "event", request.Event)
			err = s.connectorTriggers.OpenEndpoint(ctx, ep)
		}
		if err != nil {
			triggerReply(w, 0, nil, err)
			return
		}
		if secret.Secret != "" {
			triggerReply(w, 200, secret, nil)
			return
		}
		setup, err := control.WebhookSetup(ctx, scope, connector)
		if err == nil {
			err = s.connectorTriggers.AddWebhookHealth(ctx, org, &setup)
		}
		triggerReply(w, 200, setup, err)
	}
}

// forgetWebhookSecrets follows a purge of upstream credentials. A person's
// account can be purged only because it signed in again: then its webhooks stay.
func (s *Server) forgetWebhookSecrets(r *http.Request, org, connector, user string, disconnected bool) error {
	if s.triggerControlPlane == nil || (user != "" && !disconnected) {
		return nil
	}
	owner := strings.TrimPrefix(user, "eu:")
	err := s.triggerControlPlane.ForgetWebhookSecrets(r.Context(), org, connector, owner)
	if owner == "" && err != nil {
		// ResolveEndpoint already refuses what is not of the live connection.
		slog.Warn("stale connector webhook secrets kept", "org", org, "server", connector, "error", err)
		return nil
	}
	return err
}

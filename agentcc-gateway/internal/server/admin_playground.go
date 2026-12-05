package server

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"

	gatewayadmin "github.com/futureagi/agentcc-gateway/internal/contracts/generated"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Keep the peer's deadline and disconnect signal, not its inspection state,
// credentials or other request-scoped values. Chat authenticates independently.
type playgroundContext struct{ context.Context }

func (playgroundContext) Value(any) any { return nil }

// Only a server-created inner request carries this resolver. Its adapters
// must never be reused by a live request (or evicted by a live refresh).
type playgroundDispatchKey struct{}

func (h *Handlers) orgProviders(ctx context.Context) orgProviderResolver {
	if scoped, ok := ctx.Value(playgroundDispatchKey{}).(orgProviderResolver); ok {
		return scoped
	}
	return h.orgProviderResolver
}

func isPlaygroundDispatch(ctx context.Context) bool {
	_, ok := ctx.Value(playgroundDispatchKey{}).(orgProviderResolver)
	return ok
}

func (s *Server) playground(orgs *OrgConfigHandlers) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if !orgs.requireAdmin(w, r) {
			return
		}
		keys := s.handlers.keyStore
		if keys == nil || orgs.store == nil {
			models.WriteError(w, models.ErrServiceUnavailable("Playground requires organization-scoped gateway key authentication"))
			return
		}
		orgID := r.URL.Query().Get("org_id") // path parameter set by the router
		var req struct {
			Prompt       string                  `json:"prompt"`
			Model        string                  `json:"model"`
			SystemPrompt string                  `json:"system_prompt"`
			Config       *gatewayadmin.OrgConfig `json:"config"`
		}
		// Allow the chat body budget plus one control-plane org payload. Chat
		// independently enforces its own configured limit on the inner body.
		d := json.NewDecoder(http.MaxBytesReader(w, r.Body, s.handlers.maxBodySize+(1<<20)))
		d.DisallowUnknownFields()
		if err := d.Decode(&req); err != nil || d.Decode(new(any)) != io.EOF || orgID == "" || req.Model == "" || req.Prompt == "" {
			// Decoder errors can repeat values from credential-bearing config.
			models.WriteError(w, models.ErrBadRequest("invalid_request", "Invalid playground request"))
			return
		}
		var cfg *tenant.OrgConfig
		if req.Config != nil {
			var err error
			cfg, err = orgs.applyOrgConfig(orgID, req.Config)
			if err != nil {
				models.WriteError(w, models.ErrBadRequest("invalid_contract", "Invalid gateway org config"))
				return
			}
		} else {
			cfg = orgs.store.Get(orgID)
		}

		messages := make([]map[string]string, 0, 2)
		if req.SystemPrompt != "" {
			messages = append(messages, map[string]string{"role": "system", "content": req.SystemPrompt})
		}
		messages = append(messages, map[string]string{"role": "user", "content": req.Prompt})
		var body bytes.Buffer
		encoder := json.NewEncoder(&body)
		encoder.SetEscapeHTML(false)
		if err := encoder.Encode(map[string]any{"model": req.Model, "messages": messages}); err != nil {
			models.WriteError(w, models.ErrInternal("Could not build playground chat"))
			return
		}
		ctx := tenant.WithConfigSnapshot(playgroundContext{r.Context()}, orgID, cfg)
		cache := s.handlers.orgProviderCache.ForSingleAttempt()
		defer cache.EvictAll()
		ctx = context.WithValue(ctx, playgroundDispatchKey{}, orgProviderResolver{cache})
		chat, err := http.NewRequestWithContext(ctx, http.MethodPost, "/v1/chat/completions", &body)
		if err != nil {
			models.WriteError(w, models.ErrInternal("Could not build playground chat"))
			return
		}
		chat.RemoteAddr = r.RemoteAddr
		for _, v := range r.Header.Values("X-Forwarded-For") {
			chat.Header.Add("X-Forwarded-For", v)
		}
		raw, release := keys.NewPlaygroundKey(orgID)
		defer release()
		chat.Header.Set("Authorization", "Bearer "+raw)
		chat.Header.Set("Content-Type", "application/json")
		chat.Header.Set("Cache-Control", "no-store")
		// Distinguish actual chat outcomes (including 403/446) from an
		// admin/setup error, or an older replica without this endpoint.
		w.Header().Set("X-Playground-Chat", "1")
		s.httpServer.Handler.ServeHTTP(w, chat)
	}
}

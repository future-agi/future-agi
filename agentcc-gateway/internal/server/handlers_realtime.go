package server

import (
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"time"

	"github.com/gorilla/websocket"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/realtime"
)

// RealtimeHandler handles WebSocket-based realtime API sessions.
type RealtimeHandler struct {
	tracker            *realtime.SessionTracker
	registry           *providers.Registry
	keyStore           *auth.KeyStore
	maxSessionDuration time.Duration
	pingInterval       time.Duration
	pongTimeout        time.Duration
	readBufferSize     int
	writeBufferSize    int
	maxMessageSize     int64
	upgrader           websocket.Upgrader
	logger             *slog.Logger
	// known is the catalogue check of a gateway with keys
	// (Handlers.catalogueKnows); nil when there is no catalogue.
	known func(providerID, model string) bool
}

// NewRealtimeHandler creates a new handler for the realtime API.
func NewRealtimeHandler(tracker *realtime.SessionTracker, registry *providers.Registry, keyStore *auth.KeyStore, cfg realtimeHandlerConfig) *RealtimeHandler {
	return &RealtimeHandler{
		tracker:            tracker,
		registry:           registry,
		keyStore:           keyStore,
		maxSessionDuration: cfg.MaxSessionDuration,
		pingInterval:       cfg.PingInterval,
		pongTimeout:        cfg.PongTimeout,
		readBufferSize:     cfg.ReadBufferSize,
		writeBufferSize:    cfg.WriteBufferSize,
		maxMessageSize:     cfg.MaxMessageSize,
		upgrader: websocket.Upgrader{
			ReadBufferSize:  cfg.ReadBufferSize,
			WriteBufferSize: cfg.WriteBufferSize,
			CheckOrigin:     makeOriginChecker(cfg.AllowedOrigins),
		},
		logger: slog.Default(),
	}
}

// realtimeHandlerConfig holds realtime handler configuration.
type realtimeHandlerConfig struct {
	MaxSessionDuration time.Duration
	PingInterval       time.Duration
	PongTimeout        time.Duration
	ReadBufferSize     int
	WriteBufferSize    int
	MaxMessageSize     int64
	AllowedOrigins     []string
}

// makeOriginChecker returns a CheckOrigin function for WebSocket upgrades.
// If allowedOrigins contains "*", all origins are allowed. Otherwise, the
// origin must match one of the configured values. Non-browser clients
// (empty Origin header) are always allowed.
func makeOriginChecker(allowedOrigins []string) func(*http.Request) bool {
	// If no origins configured or wildcard, allow all.
	for _, o := range allowedOrigins {
		if o == "*" {
			return func(r *http.Request) bool { return true }
		}
	}
	allowed := make(map[string]bool, len(allowedOrigins))
	for _, o := range allowedOrigins {
		allowed[o] = true
	}
	return func(r *http.Request) bool {
		origin := r.Header.Get("Origin")
		if origin == "" {
			return true // non-browser client
		}
		return allowed[origin]
	}
}

// HandleRealtime handles GET /v1/realtime — WebSocket upgrade and session management.
func (rh *RealtimeHandler) HandleRealtime(w http.ResponseWriter, r *http.Request) {
	model := r.URL.Query().Get("model")
	if model == "" {
		http.Error(w, `{"error":{"message":"model query parameter is required","type":"invalid_request_error"}}`, http.StatusBadRequest)
		return
	}

	// Extract API key for auth: prefer the same header key KeyAuth checked (Bearer / x-api-key)
	// before falling back to ?api_key=, and if KeyAuth already authenticated a key on this request,
	// require the realtime key to match it so a caller cannot bypass KeyAuth's IP/scope checks.
	rawKey := middleware.RequestAPIKey(r)
	if rawKey == "" {
		rawKey = r.URL.Query().Get("api_key")
	}

	// Validate API key through the key store.
	orgID := "default"
	var apiKey *auth.APIKey
	if rh.keyStore != nil {
		if rawKey == "" {
			http.Error(w, `{"error":{"message":"API key is required","type":"authentication_error"}}`, http.StatusUnauthorized)
			return
		}
		if rh.keyStore.ConfigKeyPending(rawKey) {
			models.WriteError(w, &models.APIError{Status: http.StatusServiceUnavailable,
				Type: models.ErrTypeServer, Code: "key_list_not_loaded", Message: "Waiting for the first control-plane key list"})
			return
		}
		if rh.keyStore.KeySyncPending(rawKey) {
			models.WriteError(w, middleware.ErrGatewayStarting())
			return
		}
		authed, authErr := rh.keyStore.AuthenticateContext(r.Context(), rawKey)
		if errors.Is(authErr, auth.ErrAuthStoreUnavailable) {
			models.WriteError(w, middleware.ErrAuthStoreUnavailable())
			return
		}
		apiKey = rh.keyStore.Snapshot(authed)
		if apiKey == nil {
			http.Error(w, `{"error":{"message":"Invalid API key","type":"authentication_error"}}`, http.StatusUnauthorized)
			return
		}
		if gateID, hasGateID := middleware.KeyIdentity(r.Context()); hasGateID && gateID.KeyID != "" && apiKey.ID != gateID.KeyID {
			models.WriteError(w, models.ErrUnauthorized("Realtime API key must match the authenticated request key"))
			return
		}
		if id, ok := apiKey.Metadata["org_id"]; ok && id != "" {
			orgID = id
		}
		if apiKey.Metadata[metaBundleTier] != "" {
			models.WriteError(w, &models.APIError{
				Status:  http.StatusForbidden,
				Type:    models.ErrTypePermission,
				Code:    "bundle_endpoint_excluded",
				Message: "Realtime audio sessions are excluded from bundle funding",
			})
			return
		}
		// The org-confinement guard chat applies (Handlers.orgProvidersOnly):
		// a key limited to its org's providers never gets the gateway's own
		// provider. A session is relayed with no budget, credits, guardrails
		// or request log, so it is refused before any provider is resolved
		// or a session slot taken; confinement through the org's own
		// provider build is for the release that ships a realtime provider.
		if apiKey.KeyType != "internal" && !middleware.IsLicenseAuthorized(r.Context()) {
			models.WriteError(w, models.ErrForbidden(fmt.Sprintf("model %q is not available for this API key", model)))
			return
		}
		if !apiKey.CanAccessModel(model) {
			models.WriteError(w, models.ErrForbidden(fmt.Sprintf("model %q is not allowed for this API key", model)))
			return
		}
	}

	// Check concurrent session limit.
	if !rh.tracker.TryAcquire(orgID) {
		http.Error(w, `{"error":{"message":"Maximum concurrent realtime sessions exceeded","type":"rate_limit_error"}}`, http.StatusTooManyRequests)
		return
	}

	// Resolve provider: on a gateway with keys only an internal key or a
	// licence-authorized request gets here, and it is served only catalogue
	// or configured models.
	provider, err := rh.resolve(model)
	if err != nil {
		rh.tracker.Release(orgID)
		http.Error(w, fmt.Sprintf(`{"error":{"message":"No provider for model %q","type":"not_found_error"}}`, model), http.StatusNotFound)
		return
	}
	if apiKey != nil && !apiKey.CanAccessProvider(provider.ID()) {
		rh.tracker.Release(orgID)
		models.WriteError(w, errKeyProviderDenied(provider.ID()))
		return
	}

	rp, ok := provider.(providers.RealtimeProvider)
	if !ok {
		rh.tracker.Release(orgID)
		models.WriteError(w, &models.APIError{Status: http.StatusNotImplemented,
			Type: models.ErrTypeServer, Code: "realtime_not_supported",
			Message: "Provider does not support realtime API; generic realtime is not supported, use a documented vendor speech route"})
		return
	}

	// Get upstream connection params.
	providerURL, err := rp.RealtimeURL(model)
	if err != nil {
		rh.tracker.Release(orgID)
		models.WriteError(w, models.ErrUpstreamProvider(http.StatusBadGateway, "Failed to get provider URL: "+models.RedactCredentials(err.Error())))
		return
	}
	providerHeaders, err := rp.RealtimeHeaders(model)
	if err != nil {
		rh.tracker.Release(orgID)
		models.WriteError(w, models.ErrUpstreamProvider(http.StatusBadGateway, "Failed to get provider headers: "+models.RedactCredentials(err.Error())))
		return
	}

	// Upgrade client connection.
	clientConn, err := rh.upgrader.Upgrade(w, r, nil)
	if err != nil {
		rh.tracker.Release(orgID)
		rh.logger.Error("websocket upgrade failed", "error", err)
		return
	}

	// Connect to upstream provider bound to the request context so client
	// disconnect cancels the upstream WebSocket handshake immediately.
	dialer := websocket.Dialer{
		HandshakeTimeout: 10 * time.Second,
		Subprotocols:     rp.RealtimeSubprotocols(),
	}
	providerConn, _, err := dialer.DialContext(r.Context(), providerURL, providerHeaders)
	if err != nil {
		rh.tracker.Release(orgID)
		safeErr := models.RedactForCaller(err.Error())
		closeMsg := websocket.FormatCloseMessage(4502, "Unable to connect to upstream provider: "+safeErr)
		clientConn.WriteControl(websocket.CloseMessage, closeMsg, time.Now().Add(2*time.Second))
		clientConn.Close()
		rh.logger.Error("upstream connection failed", "model", model, "error", safeErr)
		return
	}

	// Create session.
	requestID := models.GetRequestID(r.Context())
	sessionID := fmt.Sprintf("rt-%s", requestID)
	session := realtime.NewSession(sessionID, requestID, orgID, model, provider.ID(), clientConn, providerConn)
	rh.tracker.Register(session)

	// Session timeout and request-context cancellation watcher.
	go func() {
		var timeoutCh <-chan time.Time
		if rh.maxSessionDuration > 0 {
			timer := time.NewTimer(rh.maxSessionDuration)
			defer timer.Stop()
			timeoutCh = timer.C
		}
		select {
		case <-timeoutCh:
			if !session.IsClosed() {
				session.Close("timeout")
			}
		case <-r.Context().Done():
			if !session.IsClosed() {
				session.Close("client_cancelled")
			}
		case <-session.StopChan():
		}
	}()

	// Send gateway event.
	gatewayEvent, _ := json.Marshal(map[string]string{
		"type":       "gateway.session.created",
		"session_id": sessionID,
		"request_id": requestID,
	})
	clientConn.WriteMessage(websocket.TextMessage, gatewayEvent)

	// Start relay (blocks until session is done).
	relayConfig := realtime.RelayConfig{
		ChannelBufferSize: 64,
		PingInterval:      rh.pingInterval,
		PongTimeout:       rh.pongTimeout,
		MaxMessageSize:    rh.maxMessageSize,
	}
	relay := realtime.NewRelay(session, relayConfig, rh.logger)
	relay.Start()

	// Post-session cleanup.
	session.Close("relay_done")
	usage := session.Usage.Snapshot()

	rh.logger.Info("realtime session ended",
		"session_id", sessionID,
		"model", model,
		"provider", provider.ID(),
		"duration", session.Duration(),
		"input_tokens", usage.InputTokens,
		"output_tokens", usage.OutputTokens,
		"messages", usage.TotalMessages,
		"close_reason", session.Reason(),
	)

	rh.tracker.Release(orgID)
	rh.tracker.Unregister(sessionID)
}

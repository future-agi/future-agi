package server

import (
	"crypto/ed25519"
	"encoding/base64"
	"encoding/hex"
	"log/slog"
	"net/http"
	"os"
	"strings"
	"sync"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/connectorproxy"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pcae"
)

// DefaultConnectorProxyEffectClassifier is the authoritative server-side
// algebraic effect classifier for connector-proxy vendor calls:
//   - GET / HEAD / OPTIONS -> EffectPure
//   - POST / PUT / PATCH / DELETE -> EffectIrreversible (fail-closed PCAE gate)
//   - Any other method -> "" (unclassified; fails closed when FailClosedOnUnknown is true)
func DefaultConnectorProxyEffectClassifier(_ string, method, _ string) pcae.EffectClass {
	switch strings.ToUpper(strings.TrimSpace(method)) {
	case http.MethodGet, http.MethodHead, http.MethodOptions:
		return pcae.EffectPure
	case http.MethodPost, http.MethodPut, http.MethodPatch, http.MethodDelete:
		return pcae.EffectIrreversible
	default:
		return ""
	}
}

// SetConnectorProxyPCAE configures the PCAE gate, effect classifier, and
// optional server-authoritative state root resolver for /v1/connectors/{serverId}/proxy.
func (s *Server) SetConnectorProxyPCAE(
	gate *pcae.Gate,
	classifier func(serverID, method, path string) pcae.EffectClass,
	stateRootResolver func(r *http.Request, tenantID, serverID string) (string, error),
) {
	s.pcaeGate = gate
	s.pcaeClassifier = classifier
	s.pcaeStateRootResolver = stateRootResolver
}

func buildConnectorProxyPCAE(cfg *config.Config) (*pcae.Gate, bool) {
	var pcfg config.PCAEConfig
	if cfg != nil {
		pcfg = cfg.Security.PCAE
	}

	keys := make(map[string]pcae.SigningKey)
	for _, k := range pcfg.Keys {
		id := strings.TrimSpace(k.KeyID)
		if id == "" {
			continue
		}
		switch pcae.Algorithm(strings.ToLower(strings.TrimSpace(k.Algorithm))) {
		case pcae.AlgHMACSHA256:
			if len(k.HMACSecret) >= 16 {
				keys[id] = pcae.SigningKey{
					Algorithm:  pcae.AlgHMACSHA256,
					HMACSecret: []byte(k.HMACSecret),
				}
			}
		case pcae.AlgEd25519:
			if pub, ok := decodeEd25519Public(k.Ed25519Public); ok {
				keys[id] = pcae.SigningKey{
					Algorithm:     pcae.AlgEd25519,
					Ed25519Public: pub,
				}
			}
		}
	}

	// Environment overrides / bootstrap for containerized deployments.
	envKeyID := strings.TrimSpace(os.Getenv("OMEGA_PCAE_KEY_ID"))
	if envKeyID == "" {
		envKeyID = "omega-pcae-default"
	}
	if sec := os.Getenv("OMEGA_PCAE_HMAC_SECRET"); len(sec) >= 16 {
		keys[envKeyID] = pcae.SigningKey{
			Algorithm:  pcae.AlgHMACSHA256,
			HMACSecret: []byte(sec),
		}
	}
	if rawPub := strings.TrimSpace(os.Getenv("OMEGA_PCAE_ED25519_PUBLIC_KEY")); rawPub != "" {
		if pub, ok := decodeEd25519Public(rawPub); ok {
			keys[envKeyID] = pcae.SigningKey{
				Algorithm:     pcae.AlgEd25519,
				Ed25519Public: pub,
			}
		}
	}

	envEnabled := strings.EqualFold(strings.TrimSpace(os.Getenv("OMEGA_PCAE_ENABLED")), "true") ||
		strings.TrimSpace(os.Getenv("OMEGA_PCAE_ENABLED")) == "1"
	active := pcfg.Enabled || envEnabled || len(keys) > 0
	if !active {
		return nil, false
	}
	if len(keys) == 0 {
		// Enabled without keys: keep active=true with nil gate so irreversible
		// calls fail closed with 403 pcae_verifier_unconfigured.
		slog.Warn("connector proxy PCAE enabled without valid verification keys; irreversible calls will fail closed")
		return nil, true
	}

	v, err := pcae.NewVerifier(pcae.VerifierConfig{
		Keys:         keys,
		MaxTTL:       pcfg.MaxTTL,
		MaxClockSkew: pcfg.MaxClockSkew,
	})
	if err != nil {
		slog.Error("failed to initialize PCAE verifier; irreversible calls will fail closed", "error", err)
		return nil, true
	}

	requiredInv := append([]string(nil), pcfg.RequiredInvariants...)
	if envInv := strings.TrimSpace(os.Getenv("OMEGA_PCAE_REQUIRED_INVARIANTS")); envInv != "" {
		for _, part := range strings.Split(envInv, ",") {
			if t := strings.TrimSpace(part); t != "" {
				requiredInv = append(requiredInv, t)
			}
		}
	}

	gate := pcae.NewGate(v, requiredInv...)
	// Fail-closed on unknown/unclassified effects by default when PCAE is configured.
	gate.FailClosedOnUnknown = true
	if pcfg.FailClosedOnUnknown != nil {
		gate.FailClosedOnUnknown = *pcfg.FailClosedOnUnknown
	}
	if envFailClosed := strings.TrimSpace(os.Getenv("OMEGA_PCAE_FAIL_CLOSED_ON_UNKNOWN")); envFailClosed != "" {
		gate.FailClosedOnUnknown = envFailClosed == "1" || strings.EqualFold(envFailClosed, "true")
	}
	gate.RequireStateRoot = pcfg.RequireStateRoot ||
		strings.TrimSpace(os.Getenv("OMEGA_PCAE_REQUIRE_STATE_ROOT")) == "1" ||
		strings.EqualFold(strings.TrimSpace(os.Getenv("OMEGA_PCAE_REQUIRE_STATE_ROOT")), "true")
	return gate, true
}

func decodeEd25519Public(raw string) (ed25519.PublicKey, bool) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return nil, false
	}
	if b, err := hex.DecodeString(trimmed); err == nil && len(b) == ed25519.PublicKeySize {
		return ed25519.PublicKey(b), true
	}
	for _, enc := range []*base64.Encoding{base64.RawURLEncoding, base64.URLEncoding, base64.StdEncoding} {
		if b, err := enc.DecodeString(trimmed); err == nil && len(b) == ed25519.PublicKeySize {
			return ed25519.PublicKey(b), true
		}
	}
	return nil, false
}

// The integrator mounts this with the ordinary /v1 key/license gates intact.
func (s *Server) registerConnectorProxyRoutes(router *Router) {
	var records *manifest.Catalog
	if cat, err := connectors.Load(s.cfg.Connectors.CatalogDir); err == nil {
		records = cat.Records
	}
	router.Handle("POST", "/v1/connectors/{serverId}/proxy", s.connectorProxyHandler(records))
}

func (s *Server) connectorProxyHandler(records *manifest.Catalog) http.HandlerFunc {
	var (
		initOnce   sync.Once
		gate       *pcae.Gate
		classifier func(serverID, method, path string) pcae.EffectClass
		stateRoot  func(r *http.Request, tenantID, serverID string) (string, error)
		active     bool
	)
	initPCAE := func() {
		if s.pcaeGate != nil || s.pcaeClassifier != nil {
			gate = s.pcaeGate
			classifier = s.pcaeClassifier
			if classifier == nil {
				classifier = DefaultConnectorProxyEffectClassifier
			}
			stateRoot = s.pcaeStateRootResolver
			active = true
			return
		}
		gate, active = buildConnectorProxyPCAE(s.cfg)
		if active {
			classifier = DefaultConnectorProxyEffectClassifier
			stateRoot = s.pcaeStateRootResolver
		}
	}

	return func(w http.ResponseWriter, r *http.Request) {
		initOnce.Do(initPCAE)
		// MCP is installed after some route registrations; read it at request time.
		// Reuse the persistent PCAE gate across requests so monotonic anti-replay
		// state is preserved for the server's lifetime.
		h := connectorproxy.New(s.mcp, records)
		if active {
			h.WithPCAEGate(gate, classifier)
			if stateRoot != nil {
				h.WithStateRootResolver(stateRoot)
			}
		}
		h.Serve(w, r, r.URL.Query().Get("serverId"))
	}
}

package server

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/gorilla/websocket"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// Cartesia names the model in each synthesis request rather than in the URL, so the gateway
// learns it only from the messages. A key's model restrictions must hold for those requests: a
// model the key may not use never reaches Cartesia, whether it is the connection's first
// request or a later one on a connection that started with an allowed model.
func TestCartesiaSynthesisEnforcesTheKeysModelRestrictions(t *testing.T) {
	cases := []struct {
		name      string
		requests  []string
		forwarded []string
	}{
		{"first request names a disallowed model", []string{"sonic-3"}, nil},
		{"connection switches to a disallowed model", []string{"sonic-2", "sonic-3", "sonic-2"}, []string{"sonic-2"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var mu sync.Mutex
			var upstreamModels []string
			upgrader := websocket.Upgrader{}
			cartesia := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				conn, err := upgrader.Upgrade(w, r, nil)
				if err != nil {
					return
				}
				defer conn.Close()
				for {
					_, data, err := conn.ReadMessage()
					if err != nil {
						return
					}
					var m struct {
						ModelID string `json:"model_id"`
					}
					json.Unmarshal(data, &m)
					mu.Lock()
					upstreamModels = append(upstreamModels, m.ModelID)
					mu.Unlock()
					conn.WriteMessage(websocket.TextMessage, []byte(`{"type":"done"}`))
				}
			}))
			defer cartesia.Close()

			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{{
				Name:      "internal-service",
				Key:       "sk-internal",
				Owner:     "platform",
				KeyType:   "internal",
				Models:    []string{"cartesia/sonic-2"},
				Providers: []string{"cartesia"},
			}}
			cfg.Providers["cartesia"] = config.ProviderConfig{
				BaseURL:   cartesia.URL,
				APIKey:    "platform-cartesia-key",
				APIFormat: "cartesia",
			}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("creating registry: %v", err)
			}
			keyStore := auth.NewKeyStore(cfg.Auth)
			engine := pipeline.NewEngine(authplugin.New(keyStore, true))
			srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, testModelDBPtr(), nil, nil)
			srv.ready.Store(true)
			gateway := httptest.NewServer(srv.httpServer.Handler)
			defer gateway.Close()

			client, _, err := websocket.DefaultDialer.Dial(
				"ws"+strings.TrimPrefix(gateway.URL, "http")+"/cartesia/tts/websocket",
				http.Header{"X-API-Key": {"sk-internal"}})
			if err != nil {
				t.Fatalf("dialing gateway: %v", err)
			}
			defer client.Close()

			var closeErr *websocket.CloseError
			for _, model := range tc.requests {
				request := `{"model_id":"` + model + `","transcript":"hello","voice":{"mode":"id","id":"v"}}`
				if err := client.WriteMessage(websocket.TextMessage, []byte(request)); err != nil {
					break
				}
				client.SetReadDeadline(time.Now().Add(5 * time.Second))
				if _, _, err := client.ReadMessage(); err != nil {
					if !errors.As(err, &closeErr) {
						t.Fatalf("reading the reply to %s: %v", model, err)
					}
					break
				}
			}

			if closeErr == nil || closeErr.Code != websocket.ClosePolicyViolation {
				t.Errorf("client close = %v, want a policy-violation close for sonic-3", closeErr)
			} else if !strings.Contains(closeErr.Text, "cartesia/sonic-3") {
				t.Errorf("close reason %q does not name the refused model", closeErr.Text)
			}
			mu.Lock()
			defer mu.Unlock()
			if strings.Join(upstreamModels, ",") != strings.Join(tc.forwarded, ",") {
				t.Errorf("Cartesia received models %v, want %v", upstreamModels, tc.forwarded)
			}
		})
	}
}

// When an org has no BYOK speech provider configured, a key limited to its org's providers is
// refused the platform's credential unless the platform marked the key for its own speech (the
// hosted harness's simulated caller): that key connects for transcription and synthesis alike.
// An unmarked key, or one whose marker is not exactly "true", is still refused, and an internal
// key is unaffected.
func TestSpeechRelayPlatformCredentialNeedsThePlatformMarker(t *testing.T) {
	upgrader := websocket.Upgrader{}
	vendor := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()
		for {
			if _, _, err := conn.ReadMessage(); err != nil {
				return
			}
		}
	}))
	defer vendor.Close()

	speechKey := func(name, key, keyType string, metadata map[string]string) config.AuthKeyConfig {
		return config.AuthKeyConfig{
			Name:      name,
			Key:       key,
			Owner:     "org-1",
			KeyType:   keyType,
			Providers: []string{"deepgram", "cartesia"},
			Metadata:  metadata,
		}
	}
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		speechKey("harness", "sk-harness", "byok", map[string]string{"auth_platform_speech": "true"}),
		speechKey("customer", "sk-customer", "byok", nil),
		speechKey("not-quite", "sk-not-quite", "byok", map[string]string{"auth_platform_speech": "yes"}),
		speechKey("internal-service", "sk-internal", "internal", nil),
	}
	for _, name := range []string{"deepgram", "cartesia"} {
		cfg.Providers[name] = config.ProviderConfig{
			BaseURL:   vendor.URL,
			APIKey:    "platform-" + name + "-key",
			APIFormat: name,
		}
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	keyStore := auth.NewKeyStore(cfg.Auth)
	engine := pipeline.NewEngine(authplugin.New(keyStore, true))
	srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	gateway := httptest.NewServer(srv.httpServer.Handler)
	defer gateway.Close()

	paths := map[string]string{
		"deepgram transcription": "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
		"cartesia synthesis":     "/cartesia/tts/websocket",
	}
	keys := []struct {
		key     string
		allowed bool
	}{
		{"sk-harness", true},
		{"sk-customer", false},
		{"sk-not-quite", false},
		{"sk-internal", true},
	}
	for relay, path := range paths {
		for _, k := range keys {
			t.Run(relay+"/"+k.key, func(t *testing.T) {
				url := "ws" + strings.TrimPrefix(gateway.URL, "http") + path
				conn, resp, err := websocket.DefaultDialer.Dial(url, http.Header{"X-API-Key": {k.key}})
				if conn != nil {
					defer conn.Close()
				}
				if k.allowed {
					if err != nil {
						status := 0
						if resp != nil {
							status = resp.StatusCode
						}
						t.Fatalf("dial = %v (HTTP %d), want the relay to connect", err, status)
					}
					return
				}
				if err == nil || resp == nil || resp.StatusCode != http.StatusForbidden {
					status := 0
					if resp != nil {
						status = resp.StatusCode
					}
					t.Fatalf("dial = %v (HTTP %d), want 403 for the platform's credential", err, status)
				}
				body, _ := io.ReadAll(resp.Body)
				if !strings.Contains(string(body), "platform's credentials") {
					t.Fatalf("403 body = %s, want the platform-credential refusal", body)
				}
			})
		}
	}
}

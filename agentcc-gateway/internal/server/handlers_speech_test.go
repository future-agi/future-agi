package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/gorilla/websocket"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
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

// Bug #22 gateway-side regression test: an ephemeral sandbox voice key carrying
// the exact canonical speech allowlist (deepgram/nova-3, deepgram/aura,
// deepgram/aura-2, cartesia/sonic-3.6, cartesia/sonic-3) + auth_platform_speech=true
// succeeds on Deepgram STT/TTS and Cartesia TTS, while unlisted speech models
// and LLM-only keys are denied with 403 / WebSocket policy violation.
func TestEphemeralVoiceKeySpeechModelAllowlist(t *testing.T) {
	upgrader := websocket.Upgrader{}
	deepgramUpstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()
		_, _, _ = conn.ReadMessage()
	}))
	defer deepgramUpstream.Close()

	cartesiaUpstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()
		for {
			_, _, err := conn.ReadMessage()
			if err != nil {
				return
			}
			_ = conn.WriteMessage(websocket.TextMessage, []byte(`{"type":"done"}`))
		}
	}))
	defer cartesiaUpstream.Close()

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:    "ephemeral-voice-key",
			Key:     "sk-ephemeral-voice",
			Owner:   "org-sandbox",
			KeyType: "byok",
			Models: []string{
				"vertex_ai/gemini-3.8-flash",
				"deepgram/nova-3",
				"deepgram/aura",
				"deepgram/aura-2",
				"cartesia/sonic-3.6",
				"cartesia/sonic-3",
			},
			Metadata: map[string]string{
				"org_id":               "org-sandbox",
				"auth_platform_speech": "true",
			},
		},
		{
			Name:    "ephemeral-llm-only-key",
			Key:     "sk-ephemeral-llm-only",
			Owner:   "org-sandbox",
			KeyType: "byok",
			Models:  []string{"vertex_ai/gemini-3.8-flash"},
			Metadata: map[string]string{
				"org_id":               "org-sandbox",
				"auth_platform_speech": "true",
			},
		},
	}
	cfg.Providers["deepgram"] = config.ProviderConfig{
		BaseURL:   deepgramUpstream.URL,
		APIKey:    "platform-deepgram-key",
		APIFormat: "deepgram",
	}
	cfg.Providers["cartesia"] = config.ProviderConfig{
		BaseURL:   cartesiaUpstream.URL,
		APIKey:    "platform-cartesia-key",
		APIFormat: "cartesia",
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	t.Cleanup(func() { registry.Close() })
	keyStore := auth.NewKeyStore(cfg.Auth)
	engine := pipeline.NewEngine(authplugin.New(keyStore, true))
	srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	gateway := httptest.NewServer(srv.httpServer.Handler)
	defer gateway.Close()
	wsBase := "ws" + strings.TrimPrefix(gateway.URL, "http")

	// Deepgram allowed paths on ephemeral voice key.
	for _, path := range []string{
		"/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
		"/deepgram/v1/speak?model=aura-luna-en",
		"/deepgram/v1/speak?model=aura-2-andromeda-en",
	} {
		t.Run("allowed"+path, func(t *testing.T) {
			conn, resp, err := websocket.DefaultDialer.Dial(wsBase+path, http.Header{"Authorization": {"Token sk-ephemeral-voice"}})
			if err != nil {
				status := 0
				if resp != nil {
					status = resp.StatusCode
				}
				t.Fatalf("dial %s failed (status=%d): %v", path, status, err)
			}
			conn.Close()
		})
	}

	// Deepgram unlisted model denied with 403.
	t.Run("denied_unlisted_deepgram_nova2", func(t *testing.T) {
		conn, resp, err := websocket.DefaultDialer.Dial(wsBase+"/deepgram/v1/listen?model=nova-2&encoding=linear16&sample_rate=16000", http.Header{"Authorization": {"Token sk-ephemeral-voice"}})
		if err == nil {
			conn.Close()
			t.Fatal("expected 403 for unlisted deepgram/nova-2")
		}
		if resp == nil || resp.StatusCode != http.StatusForbidden {
			t.Fatalf("got resp=%v err=%v, want HTTP 403", resp, err)
		}
	})

	// LLM-only key denied on Deepgram with 403.
	t.Run("denied_llm_only_key_deepgram", func(t *testing.T) {
		conn, resp, err := websocket.DefaultDialer.Dial(wsBase+"/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000", http.Header{"Authorization": {"Token sk-ephemeral-llm-only"}})
		if err == nil {
			conn.Close()
			t.Fatal("expected 403 for LLM-only key on deepgram/nova-3")
		}
		if resp == nil || resp.StatusCode != http.StatusForbidden {
			t.Fatalf("got resp=%v err=%v, want HTTP 403", resp, err)
		}
	})

	// Cartesia allowed (sonic-3.6) succeeds; unlisted (sonic-2) closes with policy violation.
	t.Run("cartesia_allowed_sonic36_and_denied_sonic2", func(t *testing.T) {
		conn, _, err := websocket.DefaultDialer.Dial(wsBase+"/cartesia/tts/websocket", http.Header{"X-API-Key": {"sk-ephemeral-voice"}})
		if err != nil {
			t.Fatalf("dial cartesia: %v", err)
		}
		defer conn.Close()

		if err := conn.WriteMessage(websocket.TextMessage, []byte(`{"model_id":"sonic-3.6","transcript":"hi","voice":{"mode":"id","id":"v"}}`)); err != nil {
			t.Fatalf("write sonic-3.6: %v", err)
		}
		conn.SetReadDeadline(time.Now().Add(5 * time.Second))
		if _, _, err := conn.ReadMessage(); err != nil {
			t.Fatalf("expected sonic-3.6 to succeed, got %v", err)
		}

		if err := conn.WriteMessage(websocket.TextMessage, []byte(`{"model_id":"sonic-2","transcript":"hi","voice":{"mode":"id","id":"v"}}`)); err != nil {
			t.Fatalf("write sonic-2: %v", err)
		}
		conn.SetReadDeadline(time.Now().Add(5 * time.Second))
		_, _, err = conn.ReadMessage()
		var closeErr *websocket.CloseError
		if !errors.As(err, &closeErr) || closeErr.Code != websocket.ClosePolicyViolation {
			t.Fatalf("expected ClosePolicyViolation for unlisted cartesia/sonic-2, got %v", err)
		}
	})
}

type speechDeadlineSpyPlugin struct {
	mu          sync.Mutex
	hasDeadline bool
	remaining   time.Duration
}

func (p *speechDeadlineSpyPlugin) Name() string  { return "speech-deadline-spy" }
func (p *speechDeadlineSpyPlugin) Priority() int { return 200 }
func (p *speechDeadlineSpyPlugin) ProcessRequest(ctx context.Context, _ *models.RequestContext) pipeline.PluginResult {
	p.mu.Lock()
	if dl, ok := ctx.Deadline(); ok {
		p.hasDeadline = true
		p.remaining = time.Until(dl)
	}
	p.mu.Unlock()
	return pipeline.ResultError(models.ErrForbidden("stop after deadline capture"))
}
func (p *speechDeadlineSpyPlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.PluginResult{}
}

func TestSpeechRelayPluginContextUsesSessionDeadlineNotDialTimeout(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "internal", Key: "sk-internal", Owner: "svc", KeyType: "internal"}}
	cfg.Providers["cartesia"] = config.ProviderConfig{
		BaseURL: "http://127.0.0.1:1", APIKey: "k-cartesia", APIFormat: "cartesia",
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	t.Cleanup(func() { registry.Close() })
	keyStore := auth.NewKeyStore(cfg.Auth)
	spy := &speechDeadlineSpyPlugin{}
	engine := pipeline.NewEngine(authplugin.New(keyStore, true), spy)
	srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	gateway := httptest.NewServer(srv.httpServer.Handler)
	defer gateway.Close()

	_, _, _ = websocket.DefaultDialer.Dial(
		"ws"+strings.TrimPrefix(gateway.URL, "http")+"/cartesia/tts/websocket",
		http.Header{"X-API-Key": {"sk-internal"}},
	)

	spy.mu.Lock()
	hasDeadline, remaining := spy.hasDeadline, spy.remaining
	spy.mu.Unlock()
	if remaining < speechMaxSession {
		t.Errorf("the checks end after %v, before a session of %v that starts after the dial", remaining, speechMaxSession)
	}
	if !hasDeadline {
		t.Fatal("expected speech relay plugin context to carry speechMaxSession deadline")
	}
	if remaining < speechMaxSession-time.Minute {
		t.Fatalf("speech relay plugin context remaining = %v, want near %v (not dial timeout %v)", remaining, speechMaxSession, speechDialTimeout)
	}
}

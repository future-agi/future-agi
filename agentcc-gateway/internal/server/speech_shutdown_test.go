package server

import (
	"context"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/gorilla/websocket"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A voice session can be open when the gateway stops. It is closed then, and what
// it used is recorded before the listeners are reported closed, whether or not
// another request held the stop up to its time limit.
func TestShutdownEndsAVoiceSessionAndRecordsItsUse(t *testing.T) {
	upgrader := websocket.Upgrader{}
	voice := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()
		for {
			if _, _, err := conn.ReadMessage(); err != nil {
				return
			}
			_ = conn.WriteMessage(websocket.TextMessage, []byte(`{"type":"ack"}`))
		}
	}))
	t.Cleanup(voice.Close)

	for _, checked := range []bool{false, true} {
		for _, held := range []bool{false, true} {
			t.Run(fmt.Sprintf("guardrail=%t/another request held=%t", checked, held), func(t *testing.T) {
				chatStarted := make(chan struct{})
				chat := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
					if r.Method != http.MethodPost {
						return // the gateway warms the connection
					}
					// Only a request whose body was read ends with its client.
					_, _ = io.Copy(io.Discard, r.Body)
					close(chatStarted)
					<-r.Context().Done()
				}))
				t.Cleanup(chat.Close)

				off := false
				cfg := config.DefaultConfig()
				cfg.Auth.Enabled = true
				cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "voice", Key: "sk-voice-stop", Owner: "org-stop", KeyType: "internal", Metadata: map[string]string{"org_id": "org-stop"}}}
				cfg.Providers["cartesia"] = config.ProviderConfig{BaseURL: voice.URL, APIKey: "k", APIFormat: "cartesia", AutoDiscover: &off}
				cfg.Providers["openai"] = config.ProviderConfig{BaseURL: chat.URL + "/v1", APIKey: "k", APIFormat: "openai", AutoDiscover: &off, Models: []string{"gpt-4o-mini"}}
				orgs := tenant.NewStore()
				org := &tenant.OrgConfig{}
				if checked {
					org.Guardrails = &tenant.GuardrailConfig{Checks: map[string]*tenant.GuardrailCheck{"speech-test": {Enabled: true, Action: "block"}}}
				}
				orgs.Set("org-stop", org)
				checks := map[string]guardrails.Guardrail{"speech-test": speechTestCheck{stage: guardrails.StagePre}}
				engine, policies := guardrails.NewEngine(config.GuardrailsConfig{DefaultTimeout: time.Second}, checks), policy.NewStore()
				used := newSpeechCapturePlugin()
				srv, _ := newSpeechBYOKGatewayWithDeps(t, cfg, orgs, testModelDBPtr(), engine, policies, guardrails.NewPlugin(engine, checks, nil, policies, orgs), used)
				releaseTestServer(t, srv)
				srv.shutdownCancelGrace = 3 * time.Second
				ln, err := net.Listen("tcp", "127.0.0.1:0")
				if err != nil {
					t.Fatal(err)
				}
				go func() { _ = srv.httpServer.Serve(ln) }()

				conn, _, err := websocket.DefaultDialer.Dial("ws://"+ln.Addr().String()+"/cartesia/tts/websocket", http.Header{
					// The session outlives the time limit of its request.
					"X-API-Key": {"sk-voice-stop"}, "X-Agentcc-Timeout": {"300ms"},
				})
				if err != nil {
					t.Fatal(err)
				}
				defer conn.Close()
				time.Sleep(400 * time.Millisecond)
				_ = conn.SetReadDeadline(time.Now().Add(10 * time.Second))
				for i := range 2 {
					if err := conn.WriteMessage(websocket.TextMessage, []byte(fmt.Sprintf(`{"model_id":"sonic-3","transcript":"hello","context_id":"t%d"}`, i))); err != nil {
						t.Fatal(err)
					}
					if _, data, err := conn.ReadMessage(); err != nil || string(data) != `{"type":"ack"}` {
						t.Fatalf("reply = (%q, %v), want ack", data, err)
					}
				}
				if held {
					// The stop does not end this request: its client does.
					heldCtx, release := context.WithCancel(context.Background())
					t.Cleanup(release)
					go func() {
						req, _ := http.NewRequestWithContext(heldCtx, http.MethodPost, "http://"+ln.Addr().String()+"/v1/chat/completions",
							strings.NewReader(`{"model":"gpt-4o-mini","messages":[{"role":"user","content":"hi"}]}`))
						req.Header.Set("Authorization", "Bearer sk-voice-stop")
						if resp, err := http.DefaultClient.Do(req); err == nil {
							resp.Body.Close()
						}
					}()
					<-chatStarted
				}

				ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
				defer cancel()
				_ = srv.shutdownListeners(ctx)

				used.mu.Lock()
				characters := ""
				for _, record := range used.records {
					characters += record.inputCharacters
				}
				used.mu.Unlock()
				if characters != "10" {
					t.Errorf("recorded characters = %q once the listeners are closed, want 10", characters)
				}
				if _, _, err := conn.ReadMessage(); !websocket.IsCloseError(err, websocket.CloseNormalClosure) || !strings.Contains(err.Error(), "server_shutdown") {
					t.Errorf("the session ended with %v, want a close frame with server_shutdown", err)
				}
			})
		}
	}
}

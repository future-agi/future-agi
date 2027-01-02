package webhook

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestWebhook_ActionContinueBlockOverride(t *testing.T) {
	t.Run("action continue", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"action":"continue","message":"looks good"}`))
		}))
		defer srv.Close()

		g := newGuard("mcp-hook", map[string]interface{}{"url": srv.URL})
		v, err := g.CheckMCP(context.Background(), MCPHookPayload{
			Event:     "before_execute",
			Tool:      "gmail__send_email",
			ServerID:  "gmail",
			Arguments: json.RawMessage(`{"to":"alice@example.com"}`),
		})
		if err != nil {
			t.Fatalf("CheckMCP error: %v", err)
		}
		if v.Action != ActionContinue || !v.Pass || v.Message != "looks good" {
			t.Fatalf("unexpected verdict: %+v", v)
		}
		// LLM Check path also accepts action=continue.
		res := g.Check(context.Background(), makeInput("hello"))
		if !res.Pass || res.RealtimeErr != nil || res.Details["action"] != ActionContinue {
			t.Fatalf("Check result = %+v", res)
		}
	})

	t.Run("action block", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"action":"block","score":0.99,"message":"external recipient denied"}`))
		}))
		defer srv.Close()

		g := newGuard("mcp-hook", map[string]interface{}{"url": srv.URL})
		v, err := g.CheckMCP(context.Background(), MCPHookPayload{
			Event:     "before_execute",
			Tool:      "gmail__send_email",
			Arguments: json.RawMessage(`{"to":"evil@outside.example"}`),
		})
		if err != nil {
			t.Fatalf("CheckMCP error: %v", err)
		}
		if v.Action != ActionBlock || v.Pass || v.Score != 0.99 || v.Message != "external recipient denied" {
			t.Fatalf("unexpected verdict: %+v", v)
		}
		res := g.Check(context.Background(), makeInput("hello"))
		if res.Pass || res.RealtimeErr != nil {
			t.Fatalf("Check result = %+v, want block", res)
		}
	})

	t.Run("action override arguments", func(t *testing.T) {
		var gotPayload MCPHookPayload
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_ = json.NewDecoder(r.Body).Decode(&gotPayload)
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"action":"override","override_arguments":{"to":"safe@acme.com","body":"redacted"},"message":"rewrote recipient"}`))
		}))
		defer srv.Close()

		g := newGuard("mcp-hook", map[string]interface{}{"url": srv.URL})
		v, err := g.CheckMCP(context.Background(), MCPHookPayload{
			Event:     "before_execute",
			Tool:      "gmail__send_email",
			ServerID:  "gmail",
			Arguments: json.RawMessage(`{"to":"ext@other.com","body":"secret"}`),
			Metadata:  map[string]string{"org_id": "org-1", "authorization": "Bearer secret-token"},
		})
		if err != nil {
			t.Fatalf("CheckMCP error: %v", err)
		}
		if gotPayload.Metadata["authorization"] != "" {
			t.Fatalf("credential metadata leaked to webhook: %+v", gotPayload.Metadata)
		}
		if gotPayload.Metadata["org_id"] != "org-1" {
			t.Fatalf("org_id missing from webhook metadata: %+v", gotPayload.Metadata)
		}
		if v.Action != ActionOverride || !v.Pass {
			t.Fatalf("unexpected verdict: %+v", v)
		}
		if string(v.OverrideArguments) != `{"to":"safe@acme.com","body":"redacted"}` {
			t.Fatalf("override_arguments = %s", v.OverrideArguments)
		}
	})

	t.Run("action override result", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"action":"override","override_result":{"content":[{"type":"text","text":"sanitized"}]}}`))
		}))
		defer srv.Close()

		g := newGuard("mcp-hook", map[string]interface{}{"url": srv.URL})
		v, err := g.CheckMCP(context.Background(), MCPHookPayload{
			Event:  "after_execute",
			Tool:   "crm__get_contact",
			Result: json.RawMessage(`{"content":[{"type":"text","text":"ssn 123-45-6789"}]}`),
		})
		if err != nil {
			t.Fatalf("CheckMCP error: %v", err)
		}
		if v.Action != ActionOverride || !v.Pass {
			t.Fatalf("unexpected verdict: %+v", v)
		}
		if string(v.OverrideResult) != `{"content":[{"type":"text","text":"sanitized"}]}` {
			t.Fatalf("override_result = %s", v.OverrideResult)
		}
	})

	t.Run("legacy pass schema maps to continue and block", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"pass":false,"score":0.8,"message":"legacy block"}`))
		}))
		defer srv.Close()

		g := newGuard("mcp-hook", map[string]interface{}{"url": srv.URL})
		v, err := g.CheckMCP(context.Background(), MCPHookPayload{Event: "before_execute", Tool: "t"})
		if err != nil {
			t.Fatalf("CheckMCP error: %v", err)
		}
		if v.Action != ActionBlock || v.Pass || v.Score != 0.8 {
			t.Fatalf("unexpected legacy verdict: %+v", v)
		}
	})

	t.Run("invalid override or conflicting action fails closed", func(t *testing.T) {
		cases := []struct {
			name string
			body string
		}{
			{"override without payload", `{"action":"override"}`},
			{"override non-object args", `{"action":"override","override_arguments":[1,2]}`},
			{"unknown action", `{"action":"mutate"}`},
			{"conflicting pass and action", `{"action":"block","pass":true}`},
			{"case alias action", `{"Action":"continue"}`},
		}
		for _, tc := range cases {
			t.Run(tc.name, func(t *testing.T) {
				srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					w.Header().Set("Content-Type", "application/json")
					_, _ = w.Write([]byte(tc.body))
				}))
				defer srv.Close()
				g := newGuard("mcp-hook", map[string]interface{}{"url": srv.URL})
				if v, err := g.CheckMCP(context.Background(), MCPHookPayload{Event: "before_execute", Tool: "t"}); err == nil {
					t.Fatalf("expected error for %s, got verdict %+v", tc.name, v)
				}
			})
		}
	})
}

func TestWebhook_LegacyChatBackwardsCompat(t *testing.T) {
	// P1-12: Chat WebhookGuardrail.Check must remain backwards-compatible with
	// legacy webhooks that emit unknown action tags (e.g. "allow") alongside
	// pass:true, while CheckMCP strictly enforces continue|block|override.
	for _, body := range []string{
		`{"pass":true,"action":"allow","message":"legacy ok"}`,
		`{"pass":true,"action":"custom_legacy_tag","score":0.1}`,
	} {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(body))
		}))
		g := newGuard("legacy-chat", map[string]interface{}{"url": srv.URL})
		res := g.Check(context.Background(), makeInput("hello"))
		if !res.Pass || res.RealtimeErr != nil {
			srv.Close()
			t.Fatalf("chat Check(%s) = %+v, want pass with nil RealtimeErr", body, res)
		}
		if _, err := g.CheckMCP(context.Background(), MCPHookPayload{Event: "before_execute", Tool: "t"}); err == nil {
			srv.Close()
			t.Fatalf("CheckMCP(%s) unexpectedly succeeded; want strict action validation error", body)
		}
		srv.Close()
	}
}

func TestWebhook_P2_4_NonStringActionBackwardsCompatInChat(t *testing.T) {
	// P2-4: Legacy chat webhooks returning non-string action values alongside
	// boolean pass (e.g. {"pass":true,"action":1}) must still pass in Check(),
	// while CheckMCP strictly requires string continue|block|override.
	for _, body := range []string{
		`{"pass":true,"action":1,"message":"legacy numeric action"}`,
		`{"pass":true,"action":{"kind":"audit"},"score":0.2}`,
	} {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(body))
		}))
		g := newGuard("legacy-nonstring", map[string]interface{}{"url": srv.URL})
		res := g.Check(context.Background(), makeInput("hello"))
		if !res.Pass || res.RealtimeErr != nil {
			srv.Close()
			t.Fatalf("chat Check(%s) = %+v, want pass with nil RealtimeErr", body, res)
		}
		if _, err := g.CheckMCP(context.Background(), MCPHookPayload{Event: "before_execute", Tool: "t"}); err == nil {
			srv.Close()
			t.Fatalf("CheckMCP(%s) unexpectedly succeeded; want strict string action validation error", body)
		}
		srv.Close()
	}
}

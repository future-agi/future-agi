package webhook

import (
	"context"
	"encoding/json"
	"io"
	"maps"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/mcp/egress"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// These tests reach httptest servers on loopback; the org constructor
// now dials through the guarded egress dialer, so newGuard is New with a
// dialer that lists loopback (mustGuard is in webhook_egress_test.go).
func newGuard(name string, cfg map[string]interface{}) *WebhookGuardrail {
	d, err := egress.New(egress.Options{PrivateAllow: []string{"127.0.0.0/8", "::1"}})
	if err != nil {
		panic(err)
	}
	return New(name, cfg, d)
}

func makeInput(content string) *guardrails.CheckInput {
	raw, _ := json.Marshal(content)
	return &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Model: "gpt-4o",
			Messages: []models.Message{
				{Role: "user", Content: raw},
			},
		},
		Metadata:           map[string]string{"key": "value"},
		CallerMetadataKeys: []string{"key"},
	}
}

func TestWebhook_Pass(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(webhookResponse{
			Pass:    true,
			Score:   0.0,
			Message: "OK",
		})
	}))
	defer srv.Close()

	g := newGuard("test-hook", map[string]interface{}{"url": srv.URL})
	r := g.Check(context.Background(), makeInput("Hello"))
	if !r.Pass {
		t.Fatal("expected pass")
	}
}

func TestWebhook_Block(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(webhookResponse{
			Pass:    false,
			Score:   0.95,
			Message: "Blocked by custom policy",
		})
	}))
	defer srv.Close()

	g := newGuard("test-hook", map[string]interface{}{"url": srv.URL})
	r := g.Check(context.Background(), makeInput("Bad content"))
	if r.Pass {
		t.Fatal("expected block")
	}
	if r.Score != 0.95 {
		t.Errorf("expected score 0.95, got %f", r.Score)
	}
}

func TestWebhook_CustomHeaders(t *testing.T) {
	var receivedAuth string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		receivedAuth = r.Header.Get("Authorization")
		json.NewEncoder(w).Encode(webhookResponse{Pass: true})
	}))
	defer srv.Close()

	g := newGuard("test-hook", map[string]interface{}{
		"url": srv.URL,
		"headers": map[string]interface{}{
			"Authorization": "Bearer my-token",
		},
	})
	g.Check(context.Background(), makeInput("Hello"))

	if receivedAuth != "Bearer my-token" {
		t.Errorf("expected auth header, got %q", receivedAuth)
	}
}

func TestWebhook_ReceivesPayload(t *testing.T) {
	var received webhookRequest
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		json.NewDecoder(r.Body).Decode(&received)
		json.NewEncoder(w).Encode(webhookResponse{Pass: true})
	}))
	defer srv.Close()

	g := newGuard("test-hook", map[string]interface{}{"url": srv.URL})
	g.Check(context.Background(), makeInput("Test message"))

	if received.Metadata["key"] != "value" {
		t.Error("expected metadata to be passed")
	}
	if received.Request == nil {
		t.Error("expected request to be passed")
	}
}

// The receiver gets the caller's own dimensions and the request's org and key
// IDs, and nothing else from the request's metadata: not the caller's gateway
// key, not key metadata, whatever it is called or holds, and not the
// gateway's internal entries. The request keeps its own metadata.
func TestWebhook_PayloadSendsOnlyCallerDimensionsAndIDs(t *testing.T) {
	const gatewayKey = "sk-agentcc-webhook-test-00000000"
	keyMetadataValue := "sk-" + strings.Repeat("k", 24)
	var raw []byte
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ = io.ReadAll(r.Body)
		json.NewEncoder(w).Encode(webhookResponse{Pass: true})
	}))
	defer srv.Close()

	input := makeInput("Hello")
	input.Metadata = map[string]string{
		// Written by the gateway.
		"authorization":      "Bearer " + gatewayKey,
		"x-api-key":          gatewayKey,
		"key_webhook_secret": "synthetic-signing-value",
		"key_openai":         keyMetadataValue,
		"key_region":         "synthetic-key-region",
		"auth_key_owner":     "synthetic-owner",
		"guardrail_name":     "synthetic-guardrail",
		"org_id":             "org-1",
		"auth_key_id":        "key-1",
		// Sent by the caller.
		"custom_tag":   "prod",
		"session_ref":  "abc123",
		"api_key":      "synthetic-caller-value",
		"upstream_ref": "Bearer " + strings.Repeat("u", 20),
	}
	input.CallerMetadataKeys = []string{"custom_tag", "session_ref", "api_key", "upstream_ref"}
	before := maps.Clone(input.Metadata)

	g := newGuard("test-hook", map[string]interface{}{"url": srv.URL})
	if r := g.Check(context.Background(), input); !r.Pass {
		t.Fatalf("expected pass, got %+v", r)
	}

	for _, value := range []string{gatewayKey, "synthetic-signing-value", keyMetadataValue, "synthetic-caller-value"} {
		if strings.Contains(string(raw), value) {
			t.Errorf("webhook payload carries %q: %s", value, raw)
		}
	}
	var received webhookRequest
	if err := json.Unmarshal(raw, &received); err != nil {
		t.Fatalf("decode payload: %v", err)
	}
	want := map[string]string{
		"org_id":      "org-1",
		"auth_key_id": "key-1",
		"custom_tag":  "prod",
		"session_ref": "abc123",
	}
	if !maps.Equal(received.Metadata, want) {
		t.Errorf("webhook metadata = %v, want %v", received.Metadata, want)
	}
	if !maps.Equal(input.Metadata, before) {
		t.Error("the request's own metadata was changed")
	}
}

// With no caller dimensions, the receiver gets only the org and key IDs; with
// none of those either, it gets no metadata at all.
func TestWebhookMetadata_IdentityOnlyWithoutCallerKeys(t *testing.T) {
	md := map[string]string{
		"org_id":       "org-1",
		"auth_key_id":  "key-1",
		"custom_tag":   "prod",
		"input_tokens": "12",
	}
	want := map[string]string{"org_id": "org-1", "auth_key_id": "key-1"}
	if got := webhookMetadata(md, nil); !maps.Equal(got, want) {
		t.Errorf("webhookMetadata = %v, want %v", got, want)
	}
	if got := webhookMetadata(map[string]string{"input_tokens": "12"}, nil); got != nil {
		t.Errorf("webhookMetadata = %v, want nil", got)
	}
	if got := webhookMetadata(nil, []string{"custom_tag"}); got != nil {
		t.Errorf("webhookMetadata(nil) = %v, want nil", got)
	}
}

// The identity IDs are spelled out here rather than read from
// webhookIdentityKeys, so widening that list fails this test.
func TestWebhookIdentityKeys(t *testing.T) {
	want := []string{"org_id", "auth_key_id"}
	if !slices.Equal(webhookIdentityKeys, want) {
		t.Errorf("webhookIdentityKeys = %v, want %v", webhookIdentityKeys, want)
	}
}

func TestWebhook_ServerError_Retry(t *testing.T) {
	callCount := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		callCount++
		if callCount < 3 {
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		json.NewEncoder(w).Encode(webhookResponse{Pass: true})
	}))
	defer srv.Close()

	g := newGuard("test-hook", map[string]interface{}{
		"url":   srv.URL,
		"retry": 2,
	})
	r := g.Check(context.Background(), makeInput("Test"))
	if !r.Pass {
		t.Fatal("expected pass after retry")
	}
	if callCount != 3 {
		t.Errorf("expected 3 attempts, got %d", callCount)
	}
}

func TestWebhook_AllRetriesFail(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusInternalServerError)
	}))
	defer srv.Close()

	g := newGuard("test-hook", map[string]interface{}{
		"url":   srv.URL,
		"retry": 1,
	})
	r := g.Check(context.Background(), makeInput("Test"))
	if r.Pass {
		t.Fatal("expected fail after all retries exhausted")
	}
	if !strings.Contains(r.Message, "failed after") {
		t.Errorf("expected failure message, got %q", r.Message)
	}
}

func TestWebhook_Timeout(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		time.Sleep(5 * time.Second)
		json.NewEncoder(w).Encode(webhookResponse{Pass: true})
	}))
	defer srv.Close()

	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()

	g := newGuard("test-hook", map[string]interface{}{"url": srv.URL})
	r := g.Check(ctx, makeInput("Test"))
	if r.Pass {
		t.Fatal("expected fail on timeout")
	}
}

func TestWebhook_EmptyURL(t *testing.T) {
	g := newGuard("test-hook", nil)
	r := g.Check(context.Background(), makeInput("Test"))
	if r.Pass || r.Err == nil {
		t.Fatal("empty URL must be a typed execution failure")
	}
}

func TestWebhook_InvalidJSON_Response(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Write([]byte("not json"))
	}))
	defer srv.Close()

	g := newGuard("test-hook", map[string]interface{}{"url": srv.URL})
	r := g.Check(context.Background(), makeInput("Test"))
	if r.Pass {
		t.Fatal("expected fail on invalid JSON response")
	}
}

func TestWebhook_Name(t *testing.T) {
	g := newGuard("my-custom-guard", nil)
	if g.Name() != "my-custom-guard" {
		t.Errorf("expected custom name, got %s", g.Name())
	}
}

func TestWebhook_Details(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(webhookResponse{
			Pass:    false,
			Score:   0.8,
			Message: "Blocked",
			Details: map[string]interface{}{
				"reason": "custom_policy",
			},
		})
	}))
	defer srv.Close()

	g := newGuard("test-hook", map[string]interface{}{"url": srv.URL})
	r := g.Check(context.Background(), makeInput("Test"))
	if r.Details["reason"] != "custom_policy" {
		t.Error("expected custom details passed through")
	}
}

func TestIsWebhookConfig(t *testing.T) {
	if !IsWebhookConfig(map[string]interface{}{"url": "https://example.com"}) {
		t.Error("should detect webhook config")
	}
	if IsWebhookConfig(map[string]interface{}{"entities": []interface{}{"email"}}) {
		t.Error("non-webhook config should return false")
	}
	if IsWebhookConfig(nil) {
		t.Error("nil config should return false")
	}
}

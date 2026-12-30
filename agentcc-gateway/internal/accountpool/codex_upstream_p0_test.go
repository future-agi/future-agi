package accountpool

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestParseCodexHTTPErrorNested429RedactsSecretAndReset(t *testing.T) {
	secret := "tok_secret_123"
	body := []byte(`{"error":{"type":"usage_limit_reached","code":"usage_limit_reached","message":"quota for tok_secret_123","resets_in_seconds":17}}`)
	got := parseCodexHTTPError(http.StatusTooManyRequests, http.Header{"X-Codex-Primary-Used-Percent": []string{"1"}}, body, secret)
	if got.Code != "codex_quota_exceeded" || got.RetryAfterSec != 17 || got.RetryAfter != "17" {
		t.Fatalf("error = %+v", got)
	}
	if strings.Contains(got.Message, secret) || strings.Contains(got.Message, "quota for") && got.Message == "quota for "+secret {
		t.Fatalf("secret leaked in %q", got.Message)
	}
	if got.ProviderStatus != http.StatusTooManyRequests {
		t.Fatalf("provider status = %d", got.ProviderStatus)
	}
}

func TestNormalizeCodexResponsesPayload(t *testing.T) {
	body, err := normalizeCodexResponsesPayload([]byte(`{"model":"openai/gpt-5.3-codex","input":"hi","temperature":0.2,"max_output_tokens":10}`))
	if err != nil {
		t.Fatal(err)
	}
	var got map[string]any
	if err := json.Unmarshal(body, &got); err != nil {
		t.Fatal(err)
	}
	if got["model"] != "gpt-5.3-codex" || got["store"] != false || got["stream"] != true || got["instructions"] == nil {
		t.Fatalf("normalized = %s", body)
	}
	if _, ok := got["temperature"]; ok {
		t.Fatal("temperature retained")
	}
	if _, ok := got["max_output_tokens"]; ok {
		t.Fatal("max_output_tokens retained")
	}
}

func TestCodexCreateResponseAggregatesSSEAndSetsHeaders(t *testing.T) {
	old := allowInsecureLoopbackForTest.Load()
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(old)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("OpenAI-Beta") != codexOpenAIBetaHeader || r.Header.Get("originator") != codexOriginatorHeader {
			t.Errorf("headers: %v", r.Header)
		}
		raw, _ := io.ReadAll(r.Body)
		var req map[string]any
		if json.Unmarshal(raw, &req) != nil || req["stream"] != true || req["store"] != false {
			t.Errorf("payload: %s", raw)
		}
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: {\"type\":\"response.completed\",\"response\":{\"id\":\"r1\",\"status\":\"completed\"}}\n\n")
	}))
	defer srv.Close()
	p := NewCodexUpstreamProvider("tok", "acct", srv.URL, srv.Client())
	body, status, err := p.CreateResponse(context.Background(), []byte(`{"model":"gpt-5.3-codex","input":"hi"}`))
	if err != nil || status != http.StatusOK {
		t.Fatalf("status=%d err=%v", status, err)
	}
	if !strings.Contains(string(body), `"id":"r1"`) || strings.Contains(string(body), "response.completed") {
		t.Fatalf("body=%s", body)
	}
}

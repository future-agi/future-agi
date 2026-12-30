package accountpool

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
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
	body, err := normalizeCodexResponsesPayload([]byte(`{
		"model":"openai/gpt-5.3-codex",
		"input":"hi",
		"temperature":0.2,
		"top_p":0.9,
		"max_output_tokens":10,
		"max_tokens":20,
		"conversation":"conv_1",
		"prompt":{"id":"p1"},
		"previous_response_id":"resp_prev"
	}`))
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
	for _, field := range []string{"temperature", "top_p", "max_output_tokens", "max_tokens", "conversation", "prompt", "previous_response_id"} {
		if _, ok := got[field]; ok {
			t.Fatalf("unsupported field %q retained in %s", field, body)
		}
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

func TestCodexResponsesCallerCancelDoesNotWrapAs502(t *testing.T) {
	old := allowInsecureLoopbackForTest.Load()
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(old)

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		<-r.Context().Done()
	}))
	defer srv.Close()

	p := NewCodexUpstreamProvider("tok", "acct", srv.URL, srv.Client())

	ctx1, cancel1 := context.WithCancel(context.Background())
	cancel1()
	_, _, err := p.CreateResponse(ctx1, []byte(`{"model":"gpt-5.3-codex","input":"hi"}`))
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("CreateResponse canceled err = %v, want context.Canceled", err)
	}
	var apiErr *models.APIError
	if errors.As(err, &apiErr) {
		t.Fatalf("CreateResponse wrapped caller cancel in APIError: %+v", apiErr)
	}

	ctx2, cancel2 := context.WithCancel(context.Background())
	cancel2()
	_, _, err = p.StreamResponse(ctx2, []byte(`{"model":"gpt-5.3-codex","input":"hi"}`))
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("StreamResponse canceled err = %v, want context.Canceled", err)
	}
	if errors.As(err, &apiErr) {
		t.Fatalf("StreamResponse wrapped caller cancel in APIError: %+v", apiErr)
	}
}

func TestCodexCreateResponseRejectsTruncatedAndFailedSSE(t *testing.T) {
	old := allowInsecureLoopbackForTest.Load()
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(old)

	cases := []struct {
		name       string
		sse        string
		wantStatus int
	}{
		{
			name:       "cut-off without completed",
			sse:        "data: {\"type\":\"response.output_text.delta\",\"delta\":\"partial\"}\n\n",
			wantStatus: http.StatusBadGateway,
		},
		{
			name:       "response.failed event",
			sse:        "data: {\"type\":\"response.failed\",\"error\":{\"code\":\"rate_limit_exceeded\",\"message\":\"owner@example.com limited\"}}\n\n",
			wantStatus: http.StatusTooManyRequests,
		},
		{
			name:       "error event",
			sse:        "data: {\"type\":\"error\",\"error\":{\"type\":\"server_error\",\"message\":\"internal\"}}\n\n",
			wantStatus: http.StatusBadGateway,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				_, _ = io.WriteString(w, tc.sse)
			}))
			defer srv.Close()
			p := NewCodexUpstreamProvider("tok", "acct", srv.URL, srv.Client())
			body, status, err := p.CreateResponse(context.Background(), []byte(`{"model":"gpt-5.3-codex","input":"hi"}`))
			if err == nil {
				t.Fatalf("expected error for %s, got status=%d body=%s", tc.name, status, body)
			}
			if status != tc.wantStatus {
				t.Fatalf("status = %d, want %d (err=%v)", status, tc.wantStatus, err)
			}
			if strings.Contains(err.Error(), "owner@example.com") {
				t.Fatalf("sanitized stream error leaked raw message: %v", err)
			}
		})
	}
}

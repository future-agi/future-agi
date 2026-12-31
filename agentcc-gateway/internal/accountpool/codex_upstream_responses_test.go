package accountpool

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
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

// The Codex backend refuses a plain string as input, the most common form of
// the Responses API.
func TestCodexResponsesInputIsAList(t *testing.T) {
	const list = `[{"type":"message","role":"user","content":[{"type":"input_text","text":"kept"}]}]`
	for in, want := range map[string]string{
		`"hi"`: `[{"content":[{"text":"hi","type":"input_text"}],"role":"user","type":"message"}]`,
		`""`:   `[{"content":[{"text":"","type":"input_text"}],"role":"user","type":"message"}]`,
		list:   list,
		`null`: `null`,
	} {
		body, err := normalizeCodexResponsesPayload([]byte(`{"model":"gpt-5.3-codex","input":` + in + `}`))
		if err != nil {
			t.Fatal(err)
		}
		var got struct {
			Input json.RawMessage `json:"input"`
		}
		if err := json.Unmarshal(body, &got); err != nil || string(got.Input) != want {
			t.Errorf("input %s goes out as %s (%v), want %s", in, got.Input, err, want)
		}
	}
	body, err := normalizeCodexResponsesPayload([]byte(`{"model":"gpt-5.3-codex"}`))
	if err != nil || strings.Contains(string(body), `"input"`) {
		t.Errorf("a request without input goes out as %s (%v)", body, err)
	}
}

// The finished response can come with an empty output after its items were
// streamed. The client then gets the streamed items, in their order.
func TestCodexResponseKeepsTheStreamedOutput(t *testing.T) {
	const (
		reasoning = `{"id":"rs_1","type":"reasoning","summary":[]}`
		message   = `{"id":"msg_1","type":"message","role":"assistant","content":[{"type":"output_text","text":"Hello <b>"}]}`
		own       = `{"id":"msg_own","type":"message"}`
	)
	done := func(index, item string) string {
		return `data: {"type":"response.output_item.done","output_index":` + index + `,"item":` + item + "}\n\n"
	}
	streamed := done("1", message) + done("0", reasoning)
	for name, tc := range map[string]struct {
		before, output string
		want           []string // the ids of the output's items
	}{
		"empty output":         {streamed, `,"output":[]`, []string{"rs_1", "msg_1"}},
		"null output":          {streamed, `,"output":null`, []string{"rs_1", "msg_1"}},
		"no output":            {streamed, ``, []string{"rs_1", "msg_1"}},
		"its own output stays": {streamed, `,"output":[` + own + `]`, []string{"msg_own"}},
		"nothing was streamed": {"", `,"output":[]`, nil},
	} {
		t.Run(name, func(t *testing.T) {
			got, err := aggregateCodexResponsesSSE([]byte(tc.before +
				`data: {"type":"response.completed","response":{"id":"r1","status":"completed","usage":{"total_tokens":12345678901234567}` + tc.output + "}}\n\n"))
			if err != nil {
				t.Fatal(err)
			}
			var resp struct {
				ID     string `json:"id"`
				Status string `json:"status"`
				Usage  struct {
					Total json.Number `json:"total_tokens"`
				} `json:"usage"`
				Output []struct {
					ID      string `json:"id"`
					Content []struct {
						Text string `json:"text"`
					} `json:"content"`
				} `json:"output"`
			}
			if err := json.Unmarshal(got, &resp); err != nil {
				t.Fatalf("%s: %v", got, err)
			}
			var ids []string
			for _, item := range resp.Output {
				ids = append(ids, item.ID)
				if item.ID == "msg_1" && (len(item.Content) != 1 || item.Content[0].Text != "Hello <b>") {
					t.Errorf("the message lost its text: %s", got)
				}
			}
			if !slices.Equal(ids, tc.want) {
				t.Errorf("output = %v, want %v", ids, tc.want)
			}
			if resp.ID != "r1" || resp.Status != "completed" || resp.Usage.Total != "12345678901234567" {
				t.Errorf("the rest of the response changed: %s", got)
			}
		})
	}
}

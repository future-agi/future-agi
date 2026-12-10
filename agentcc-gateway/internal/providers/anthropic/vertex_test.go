package anthropic

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/gauth"
)

type vertexSeen struct {
	path, auth, apiKey, version, beta string
	body                              map[string]any
}

// fakeMetadata serves tok-1, tok-2, ... so a refresh is observable.
func fakeMetadata(t *testing.T) *atomic.Int32 {
	t.Helper()
	var n atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprintf(w, `{"access_token":"tok-%d","expires_in":3600}`, n.Add(1))
	}))
	t.Cleanup(srv.Close)
	t.Setenv("GOOGLE_APPLICATION_CREDENTIALS", "")
	t.Setenv("GCE_METADATA_HOST", srv.Listener.Addr().String())
	return &n
}

// newTestVertex builds a Vertex provider against an httptest upstream whose
// base_url path mimics Vertex. httptest is not an official Vertex host, so the
// metadata token provider is attached directly.
func newTestVertex(t *testing.T, basePath string, handler func(w http.ResponseWriter, r *http.Request, seen vertexSeen)) (*VertexProvider, *[]vertexSeen) {
	t.Helper()
	fakeMetadata(t)
	var seen []vertexSeen
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		s := vertexSeen{path: r.URL.Path, auth: r.Header.Get("Authorization"), apiKey: r.Header.Get("x-api-key"), version: r.Header.Get("anthropic-version"), beta: r.Header.Get("anthropic-beta")}
		raw, _ := io.ReadAll(r.Body)
		_ = json.Unmarshal(raw, &s.body)
		seen = append(seen, s)
		handler(w, r, s)
	}))
	t.Cleanup(srv.Close)
	v, err := NewVertex("vertex_anthropic", config.ProviderConfig{
		BaseURL: srv.URL + basePath,
		APIKey:  "must-not-be-sent",
		// Mixed case on purpose: header keys must match case-insensitively.
		Headers: map[string]string{"Anthropic-Beta": "beta-a, beta-b", "Anthropic-Version": "2023-06-01", "X-Api-Key": "must-not-be-sent"},
	})
	if err != nil {
		t.Fatal(err)
	}
	tp, err := gauth.NewTokenProvider("", gauth.ScopeCloudPlatform)
	if err != nil {
		t.Fatal(err)
	}
	v.p.tokenProvider = tp
	return v, &seen
}

const vertexMessage = `{"id":"msg_1","type":"message","role":"assistant","model":"claude-haiku-5-5","content":[{"type":"text","text":"hi"}],"stop_reason":"end_turn","usage":{"input_tokens":10,"output_tokens":5,"cache_creation_input_tokens":100,"cache_read_input_tokens":900}}`

func chatReq() *models.ChatCompletionRequest {
	return &models.ChatCompletionRequest{
		Model:    "vertex_ai/claude-haiku-5-5",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
	}
}

func TestVertex_NonStream_URLHeadersBodyUsage(t *testing.T) {
	for _, tc := range []struct{ name, base string }{
		{"global", "/v1/projects/p/locations/global"},
		{"regional", "/v1/projects/p/locations/us-east5"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			v, seen := newTestVertex(t, tc.base, func(w http.ResponseWriter, _ *http.Request, _ vertexSeen) {
				w.Write([]byte(vertexMessage))
			})
			resp, err := v.ChatCompletion(context.Background(), chatReq())
			if err != nil {
				t.Fatal(err)
			}
			s := (*seen)[0]
			if want := tc.base + "/publishers/anthropic/models/claude-haiku-5-5:rawPredict"; s.path != want {
				t.Errorf("path = %q, want %q", s.path, want)
			}
			if s.auth != "Bearer tok-1" || s.apiKey != "" || s.version != "" || s.beta != "" {
				t.Errorf("auth=%q x-api-key=%q anthropic-version=%q anthropic-beta=%q", s.auth, s.apiKey, s.version, s.beta)
			}
			if _, ok := s.body["model"]; ok {
				t.Error("body carries model")
			}
			if s.body["anthropic_version"] != "vertex-2023-10-16" {
				t.Errorf("anthropic_version = %v", s.body["anthropic_version"])
			}
			if fmt.Sprint(s.body["anthropic_beta"]) != "[beta-a beta-b]" {
				t.Errorf("anthropic_beta = %v", s.body["anthropic_beta"])
			}
			u := resp.Usage
			if u == nil || u.PromptTokens != 1010 || u.CompletionTokens != 5 || u.CachedTokens() != 900 {
				t.Fatalf("usage = %+v", u)
			}
			if resp.Choices[0].Message.Content == nil {
				t.Error("no content")
			}
		})
	}
}

func TestVertex_RegionalHostURL(t *testing.T) {
	v, err := NewVertex("v", config.ProviderConfig{BaseURL: "https://us-east5-aiplatform.googleapis.com/v1/projects/p/locations/us-east5/"})
	if err != nil {
		t.Fatal(err)
	}
	req, err := v.p.newChatRequest(context.Background(), &anthropicRequest{Model: "claude-haiku-5-5@20261001", Stream: true})
	if err != nil {
		t.Fatal(err)
	}
	if want := "https://us-east5-aiplatform.googleapis.com/v1/projects/p/locations/us-east5/publishers/anthropic/models/claude-haiku-5-5@20261001:streamRawPredict"; req.URL.String() != want {
		t.Errorf("url = %s\nwant  %s", req.URL, want)
	}
}

func TestVertex_Stream_URLAndUsage(t *testing.T) {
	v, seen := newTestVertex(t, "/v1/projects/p/locations/global", func(w http.ResponseWriter, _ *http.Request, _ vertexSeen) {
		w.Header().Set("Content-Type", "text/event-stream")
		for _, l := range []string{
			"event: message_start",
			`data: {"type":"message_start","message":{"id":"msg_1","model":"claude-haiku-5-5","usage":{"input_tokens":10,"cache_creation_input_tokens":100,"cache_read_input_tokens":900,"output_tokens":1}}}`,
			"event: content_block_delta",
			`data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}`,
			"event: message_delta",
			`data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":5}}`,
			"event: message_stop",
			`data: {"type":"message_stop"}`,
		} {
			fmt.Fprintln(w, l)
		}
	})
	req := chatReq()
	req.Stream = true
	chunks, errs := v.StreamChatCompletion(context.Background(), req)
	var usage *models.Usage
	var text strings.Builder
	for c := range chunks {
		if c.Usage != nil {
			usage = c.Usage
		}
		for _, ch := range c.Choices {
			if ch.Delta.Content != nil {
				text.WriteString(*ch.Delta.Content)
			}
		}
	}
	if err := <-errs; err != nil {
		t.Fatal(err)
	}
	s := (*seen)[0]
	if s.path != "/v1/projects/p/locations/global/publishers/anthropic/models/claude-haiku-5-5:streamRawPredict" {
		t.Errorf("path = %q", s.path)
	}
	if s.body["stream"] != true || s.body["anthropic_version"] != "vertex-2023-10-16" || s.body["model"] != nil {
		t.Errorf("body = %v", s.body)
	}
	if text.String() != "hi" {
		t.Errorf("text = %q", text.String())
	}
	if usage == nil || usage.PromptTokens != 1010 || usage.CompletionTokens != 5 || usage.CachedTokens() != 900 {
		t.Fatalf("usage = %+v", usage)
	}
}

func TestVertex_401RefreshesTokenAndRetriesOnce(t *testing.T) {
	v, seen := newTestVertex(t, "/v1/projects/p/locations/global", func(w http.ResponseWriter, _ *http.Request, s vertexSeen) {
		if s.auth == "Bearer tok-1" {
			w.WriteHeader(http.StatusUnauthorized)
			w.Write([]byte(`{"error":{"code":401,"message":"token expired","status":"UNAUTHENTICATED"}}`))
			return
		}
		w.Write([]byte(vertexMessage))
	})
	if _, err := v.ChatCompletion(context.Background(), chatReq()); err != nil {
		t.Fatal(err)
	}
	if len(*seen) != 2 || (*seen)[1].auth != "Bearer tok-2" || (*seen)[1].body["anthropic_version"] == nil {
		t.Fatalf("calls = %+v", *seen)
	}
}

func TestVertex_401TwiceIsReturnedWithoutLoop(t *testing.T) {
	v, seen := newTestVertex(t, "/v1/projects/p/locations/global", func(w http.ResponseWriter, _ *http.Request, _ vertexSeen) {
		w.WriteHeader(http.StatusUnauthorized)
		w.Write([]byte(`{"error":{"code":401,"message":"bad creds","status":"UNAUTHENTICATED"}}`))
	})
	_, err := v.ChatCompletion(context.Background(), chatReq())
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || apiErr.Status != http.StatusUnauthorized || len(*seen) != 2 {
		t.Fatalf("err=%v calls=%d", err, len(*seen))
	}
}

func TestVertex_GoogleErrorsKeepStatusAndMessage(t *testing.T) {
	for _, tc := range []struct {
		status  int
		errType string
	}{
		{http.StatusForbidden, models.ErrTypePermission},
		{http.StatusNotFound, models.ErrTypeNotFound},
		{http.StatusTooManyRequests, models.ErrTypeRateLimit},
	} {
		t.Run(fmt.Sprint(tc.status), func(t *testing.T) {
			v, _ := newTestVertex(t, "/v1/projects/p/locations/global", func(w http.ResponseWriter, _ *http.Request, _ vertexSeen) {
				w.WriteHeader(tc.status)
				fmt.Fprintf(w, `{"error":{"code":%d,"message":"upstream says no","status":"X"}}`, tc.status)
			})
			_, err := v.ChatCompletion(context.Background(), chatReq())
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("err = %v", err)
			}
			if apiErr.Status != tc.status || apiErr.Type != tc.errType || apiErr.Message != "upstream says no" {
				t.Errorf("got %+v", apiErr)
			}
			if strings.Contains(apiErr.Error(), "tok-") {
				t.Error("error leaks the access token")
			}
		})
	}
}

func TestVertex_HidesNativePassThrough(t *testing.T) {
	v, err := NewVertex("v", config.ProviderConfig{BaseURL: "https://aiplatform.googleapis.com/v1/projects/p/locations/global"})
	if err != nil {
		t.Fatal(err)
	}
	var p any = v
	if _, ok := p.(interface {
		CreateAnthropicMessage(context.Context, []byte, map[string]string) ([]byte, int, error)
	}); ok {
		t.Fatal("vertex provider exposes the native pass-through")
	}
}

func TestVertex_BadCredentialsFile(t *testing.T) {
	_, err := NewVertex("v", config.ProviderConfig{BaseURL: "https://aiplatform.googleapis.com/v1/projects/p/locations/global", CredentialsFile: t.TempDir() + "/missing.json"})
	if err == nil {
		t.Fatal("missing credentials file accepted")
	}
}

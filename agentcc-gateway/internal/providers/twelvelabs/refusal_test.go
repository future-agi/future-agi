package twelvelabs

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

// Pegasus cannot call tools, so a request that declares tools, or whose
// tool_choice asks for a tool, is refused before anything is sent, with the
// gateway's tool refusal, instead of being answered as if the tools were not
// there.
func TestToolsAndToolChoiceAreRefusedBeforeAnyUpstreamCall(t *testing.T) {
	cases := map[string]struct {
		set  func(*models.ChatCompletionRequest)
		code string
	}{
		"tools": {func(req *models.ChatCompletionRequest) {
			req.Tools = []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "lookup"}}}
		}, "unsupported_tool_policy"},
		"tools with tool_choice none": {func(req *models.ChatCompletionRequest) {
			req.Tools = []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "lookup"}}}
			req.ToolChoice = json.RawMessage(`"none"`)
		}, "unsupported_tool_policy"},
		"tool_choice required": {func(req *models.ChatCompletionRequest) {
			req.ToolChoice = json.RawMessage(`"required"`)
		}, "unsupported_tool_policy"},
		"named tool_choice": {func(req *models.ChatCompletionRequest) {
			req.ToolChoice = json.RawMessage(`{"type":"function","function":{"name":"lookup"}}`)
		}, "unsupported_tool_policy"},
		"empty tool_choice": {func(req *models.ChatCompletionRequest) {
			req.ToolChoice = json.RawMessage(`""`)
		}, "invalid_tool_choice"},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			srv, hits := countingServer(t)
			p := newTestProvider(t, srv.URL)
			req := videoRequest(t)
			tc.set(req)

			_, err := p.ChatCompletion(context.Background(), req)
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("error = %v, want an APIError", err)
			}
			if apiErr.Status != http.StatusBadRequest || apiErr.Code != tc.code || !apiErr.IsToolRefusal() {
				t.Errorf("got status %d code %q refusal=%v, want a marked 400 %s",
					apiErr.Status, apiErr.Code, apiErr.IsToolRefusal(), tc.code)
			}
			if strings.Contains(apiErr.Message, "lookup") {
				t.Errorf("message %q repeats request content", apiErr.Message)
			}

			chunks, errs := p.StreamChatCompletion(context.Background(), req)
			for range chunks {
			}
			if streamErr := <-errs; streamErr == nil {
				t.Error("the streamed request was not refused")
			}
			if got := hits.Load(); got != 0 {
				t.Errorf("the server received %d request(s) for a refused request", got)
			}
		})
	}
}

// A tool_choice that asks for no tool does not stop an ordinary Pegasus
// request, as with the other providers: "none", "auto" with no tools, and
// JSON null, which the gateway reads as unset.
func TestToolChoiceThatAsksForNoToolIsAccepted(t *testing.T) {
	for _, choice := range []string{`"none"`, `"auto"`, `null`} {
		t.Run(choice, func(t *testing.T) {
			req := videoRequest(t)
			req.ToolChoice = json.RawMessage(choice)
			if _, err := translateAnalyzeRequest(req); err != nil {
				t.Errorf("a request with tool_choice %s was refused: %v", choice, err)
			}
		})
	}
}

// Each embedding input is a separate TwelveLabs call, so a request with more
// inputs than the limit is refused before any is sent, and one at the limit
// is served.
func TestEmbeddingInputsAreBoundedBeforeAnyCall(t *testing.T) {
	var hits atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"model_name":"marengo3.0","text_embedding":{"segments":[{"float":[0.5]}]}}`))
	}))
	t.Cleanup(srv.Close)
	p := newTestProvider(t, srv.URL)

	inputs := func(n int) json.RawMessage {
		texts := make([]string, n)
		for i := range texts {
			texts[i] = "text"
		}
		raw, _ := json.Marshal(texts)
		return raw
	}

	_, err := p.CreateEmbedding(context.Background(), &models.EmbeddingRequest{Model: "marengo3.0", Input: inputs(maxEmbeddingInputs + 1)})
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || apiErr.Status != http.StatusBadRequest {
		t.Fatalf("error = %v, want a 400 for %d inputs", err, maxEmbeddingInputs+1)
	}
	if got := hits.Load(); got != 0 {
		t.Fatalf("the server received %d call(s) for a refused request", got)
	}

	resp, err := p.CreateEmbedding(context.Background(), &models.EmbeddingRequest{Model: "marengo3.0", Input: inputs(maxEmbeddingInputs)})
	if err != nil {
		t.Fatalf("a request at the limit was refused: %v", err)
	}
	if len(resp.Data) != maxEmbeddingInputs || int(hits.Load()) != maxEmbeddingInputs {
		t.Errorf("got %d embeddings from %d calls, want %d of each", len(resp.Data), hits.Load(), maxEmbeddingInputs)
	}
}

// Redirect responses are refused rather than followed.
func TestRedirectsAreNotFollowed(t *testing.T) {
	var keyed atomic.Int32
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("x-api-key") != "" {
			keyed.Add(1)
		}
		w.WriteHeader(http.StatusOK)
	}))
	t.Cleanup(target.Close)
	origin := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, target.URL+r.URL.Path, http.StatusTemporaryRedirect)
	}))
	t.Cleanup(origin.Close)

	p := newTestProvider(t, origin.URL)
	for call, callErr := range outboundCalls(t, p) {
		if callErr == nil {
			t.Errorf("%s succeeded through a redirect", call)
		} else if !errors.Is(callErr, netguard.ErrRedirectRefused) && !strings.Contains(callErr.Error(), "redirect") {
			t.Errorf("%s failed with %v, want the redirect refusal", call, callErr)
		}
	}
	if got := keyed.Load(); got != 0 {
		t.Errorf("the redirect target received the API key %d time(s)", got)
	}
}

// A configured credential that an upstream quotes back is removed before the
// message is cut to length, so one that straddles the cut leaves no prefix.
func TestUpstreamErrorRedactsBeforeTruncating(t *testing.T) {
	// The credential must not start with "twelvelabs": the message itself
	// starts with that provider name, and the check looks for the first bytes.
	secret := "cfg-credential-for-redaction-" + strings.Repeat("7", 16)
	models.AddConfigSecrets(secret)
	// The credential starts a little before the cut, so cutting first would
	// keep its first bytes.
	message := strings.Repeat("x", maxErrorMessage-10) + secret + " is invalid"
	envelope, _ := json.Marshal(map[string]string{"code": "bad_request", "message": message})
	for name, body := range map[string][]byte{"json": envelope, "text": []byte(message)} {
		t.Run(name, func(t *testing.T) {
			apiErr := parseError(http.StatusBadRequest, body)
			if strings.Contains(apiErr.Message, secret[:10]) {
				t.Errorf("message keeps part of the configured credential: %q", apiErr.Message[len(apiErr.Message)-40:])
			}
			if !utf8.ValidString(apiErr.Message) {
				t.Error("message is not valid UTF-8 after the cut")
			}
		})
	}
}

// An upstream error message is passed on to the caller, so its length is
// bounded whether or not the body is TwelveLabs' JSON envelope. The cut falls
// inside a three-byte character for the multibyte body, so it has to move back
// to a character boundary.
func TestUpstreamErrorMessagesAreBounded(t *testing.T) {
	long := strings.Repeat("x", 5*maxErrorMessage)
	multibyte := strings.Repeat("€", 2*maxErrorMessage)
	envelope, _ := json.Marshal(map[string]string{"code": "bad_request", "message": long})
	bodies := map[string][]byte{"json": envelope, "text": []byte(long), "multibyte text": []byte(multibyte)}
	for name, body := range bodies {
		t.Run(name, func(t *testing.T) {
			apiErr := parseError(http.StatusBadRequest, body)
			if got, limit := len(apiErr.Message), maxErrorMessage+64; got > limit {
				t.Errorf("message is %d bytes, want at most %d", got, limit)
			}
			if !utf8.ValidString(apiErr.Message) {
				t.Error("message is not valid UTF-8 after the cut")
			}
		})
	}
}

func TestParseErrorDoesNotForwardUpstreamCodeAsGatewayCode(t *testing.T) {
	cases := map[string]string{
		"empty":    "",
		"too long": strings.Repeat("a", 64+10),
		"spaces":   "bad code with spaces",
		"newline":  "bad_code\nsecret=123",
		"vendor":   "parameter_invalid",
	}
	for name, upstreamCode := range cases {
		t.Run(name, func(t *testing.T) {
			body, _ := json.Marshal(map[string]string{"code": upstreamCode, "message": "failed"})
			apiErr := parseError(http.StatusBadRequest, body)
			if apiErr.Status != http.StatusBadGateway || apiErr.Type != models.ErrTypeUpstream || apiErr.Code != "provider_400" {
				t.Errorf("got status=%d type=%q code=%q, want 502 %q provider_400", apiErr.Status, apiErr.Type, apiErr.Code, models.ErrTypeUpstream)
			}
			if apiErr.UpstreamStatus != http.StatusBadRequest || apiErr.ProviderStatus != http.StatusBadRequest {
				t.Errorf("got upstream=%d provider=%d, want 400", apiErr.UpstreamStatus, apiErr.ProviderStatus)
			}
		})
	}
}

func TestCreateEmbeddingEnforcesOverallTimeoutBudget(t *testing.T) {
	var hits atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		time.Sleep(80 * time.Millisecond)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"model_name":"marengo3.0","text_embedding":{"segments":[{"float":[0.1,0.2]}]}}`))
	}))
	t.Cleanup(srv.Close)

	p, err := New("twelvelabs-test", config.ProviderConfig{
		APIKey:         "test-key",
		BaseURL:        srv.URL,
		DefaultTimeout: 150 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	input, _ := json.Marshal([]string{"one", "two", "three", "four", "five"})
	_, err = p.CreateEmbedding(context.Background(), &models.EmbeddingRequest{Model: "marengo3.0", Input: input})
	if err == nil {
		t.Fatal("expected overall timeout error across sequential embeddings, got nil")
	}
	if hits.Load() >= 5 {
		t.Errorf("expected loop to stop before all 5 inputs completed, hits=%d", hits.Load())
	}
}

func TestExtractVideoAndPromptIgnoresSystemURLsAndNonHTTPParts(t *testing.T) {
	// System message URL must not be extracted as the video or stripped from system text.
	msgs := []models.Message{
		{Role: "system", Content: json.RawMessage(`"Follow https://docs.example.com/rubric strictly."`)},
		{Role: "user", Content: json.RawMessage(`"Summarize https://cdn.example.com/clip.mp4"`)},
	}
	video, prompt, err := extractVideoAndPrompt(msgs)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if video.URL != "https://cdn.example.com/clip.mp4" {
		t.Errorf("video.URL = %q, want user clip URL", video.URL)
	}
	if !strings.Contains(prompt, "https://docs.example.com/rubric") {
		t.Errorf("system prompt URL was stripped: %q", prompt)
	}

	// Non-http(s) video_url parts are ignored.
	badScheme := []models.Message{
		{Role: "user", Content: json.RawMessage(`[{"type":"text","text":"Check"},{"type":"video_url","video_url":{"url":"file:///etc/passwd"}}]`)},
	}
	if _, _, err := extractVideoAndPrompt(badScheme); err == nil {
		t.Fatal("expected error when only non-http(s) video_url is supplied")
	}
}

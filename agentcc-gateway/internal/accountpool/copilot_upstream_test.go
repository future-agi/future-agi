package accountpool

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/iotest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/testutil/allocated"
)

func TestCopilotUpstream_ExchangeCacheSingleflightAndRetryOn401(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })

	var (
		exchangeHits atomic.Int32
		chatHits     atomic.Int32
		gotTokAuth   string
		gotChatAuth  string
		gotIntID     string
	)
	var mu sync.Mutex
	var chatSrv *httptest.Server
	chatSrv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/chat/completions" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		hit := chatHits.Add(1)
		mu.Lock()
		gotChatAuth = r.Header.Get("Authorization")
		gotIntID = r.Header.Get("Copilot-Integration-Id")
		mu.Unlock()
		if r.Header.Get("Authorization") == "Bearer copilot-tok-1" && hit == 6 {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(models.ChatCompletionResponse{
			ID:      "chatcmpl-copilot",
			Object:  "chat.completion",
			Created: time.Now().Unix(),
			Model:   "gpt-4o",
			Choices: []models.Choice{{
				Index: 0,
				Message: models.Message{
					Role:    "assistant",
					Content: json.RawMessage(`"hello from copilot"`),
				},
				FinishReason: "stop",
			}},
		})
	}))
	defer chatSrv.Close()

	now := time.Now()
	tokenSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		time.Sleep(25 * time.Millisecond)
		n := exchangeHits.Add(1)
		mu.Lock()
		gotTokAuth = r.Header.Get("Authorization")
		mu.Unlock()
		if r.Header.Get("Editor-Version") == "" || r.Header.Get("Editor-Plugin-Version") == "" || r.Header.Get("User-Agent") == "" {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"token":      fmt.Sprintf("copilot-tok-%d", n),
			"expires_at": now.Add(30 * time.Minute).Unix(),
			"endpoints": map[string]any{
				"api": chatSrv.URL,
			},
		})
	}))
	defer tokenSrv.Close()

	p := NewCopilotUpstreamProvider("gho_test_token", []string{"read:user"}, tokenSrv.URL, "", tokenSrv.Client())
	p.now = func() time.Time { return now }

	// 5 concurrent requests share a single token exchange via singleflight + cache.
	var wg sync.WaitGroup
	errs := make(chan error, 5)
	for i := 0; i < 5; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			resp, err := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
				Model:    "github-models/gpt-4o",
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
			})
			if err != nil {
				errs <- err
				return
			}
			if resp.ID != "chatcmpl-copilot" {
				errs <- fmt.Errorf("unexpected resp ID: %s", resp.ID)
			}
		}()
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		t.Fatalf("concurrent ChatCompletion failed: %v", err)
	}
	if got := exchangeHits.Load(); got != 1 {
		t.Fatalf("exchangeHits = %d, want 1 (singleflight)", got)
	}
	if gotTokAuth != "token gho_test_token" {
		t.Fatalf("token exchange Authorization = %q, want token gho_test_token", gotTokAuth)
	}
	if gotIntID != "vscode-chat" {
		t.Fatalf("Copilot-Integration-Id = %q, want vscode-chat", gotIntID)
	}

	// 6th call returns 401 -> invalidates cached token, exchanges once more, and retries once.
	resp, err := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "gpt-4o",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"retry"`)}},
	})
	if err != nil || resp.ID != "chatcmpl-copilot" {
		t.Fatalf("retry ChatCompletion resp=%+v err=%v", resp, err)
	}
	if got := exchangeHits.Load(); got != 2 {
		t.Fatalf("exchangeHits after 401 retry = %d, want 2", got)
	}
	if gotChatAuth != "Bearer copilot-tok-2" {
		t.Fatalf("retried chat Authorization = %q, want Bearer copilot-tok-2", gotChatAuth)
	}
}

func TestCopilotUpstream_StreamAndModelsReadFallback(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })

	modelsSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer gho_models_only" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		flusher, _ := w.(http.Flusher)
		_, _ = fmt.Fprint(w, "data: {\"id\":\"chatcmpl-m1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"openai/gpt-4o\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"hi\"}}]}\n\n")
		if flusher != nil {
			flusher.Flush()
		}
		_, _ = fmt.Fprint(w, "data: [DONE]\n\n")
	}))
	defer modelsSrv.Close()

	tokenSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusForbidden)
	}))
	defer tokenSrv.Close()

	// Without models:read scope -> returns sanitized APIError (no fallback).
	pNoScope := NewCopilotUpstreamProvider("gho_models_only", []string{"read:user"}, tokenSrv.URL, "", tokenSrv.Client())
	pNoScope.modelsBaseURL = modelsSrv.URL
	if _, err := pNoScope.ChatCompletion(context.Background(), &models.ChatCompletionRequest{Model: "openai/gpt-4o"}); err == nil {
		t.Fatalf("expected error without models:read scope")
	} else {
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) || apiErr.Status != http.StatusForbidden {
			t.Fatalf("unexpected error: %v", err)
		}
	}

	// With models:read scope -> falls back cleanly to GitHub Models and streams SSE.
	pFallback := NewCopilotUpstreamProvider("gho_models_only", []string{"read:user", "models:read"}, tokenSrv.URL, "", tokenSrv.Client())
	pFallback.modelsBaseURL = modelsSrv.URL
	chunks, errCh := pFallback.StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "openai/gpt-4o",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"stream"`)}},
	})
	var got strings.Builder
	for chunk := range chunks {
		if len(chunk.Choices) > 0 && chunk.Choices[0].Delta.Content != nil {
			got.WriteString(*chunk.Choices[0].Delta.Content)
		}
	}
	if err := <-errCh; err != nil {
		t.Fatalf("StreamChatCompletion fallback error: %v", err)
	}
	if got.String() != "hi" {
		t.Fatalf("streamed text = %q, want hi", got.String())
	}
}

const (
	copilotRole   = "data: {\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"\"}}]}\n\n"
	copilotText   = "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"partial answer\"}}]}\n\n"
	copilotCall   = "data: {\"choices\":[{\"index\":0,\"delta\":{\"tool_calls\":[{\"index\":0,\"id\":\"c\",\"type\":\"function\",\"function\":{\"name\":\"f\",\"arguments\":\"{\"}}]}}]}\n\n"
	copilotFinish = "data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n"
	copilotUsage  = "data: {\"choices\":[],\"usage\":{\"prompt_tokens\":1,\"completion_tokens\":2,\"total_tokens\":3}}\n\n"
	copilotDone   = "data: [DONE]\n\n"
)

// copilotStreamed reads a stream, whose upstream answers with body, to its end: how many
// chunks it brought, their text and its error.
func copilotStreamed(ctx context.Context, body io.Reader) (count int, text string, err error) {
	client := &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
		resp := &http.Response{StatusCode: http.StatusOK, Header: http.Header{}, Request: r}
		if r.URL.String() == DefaultGitHubCopilotTokenURL {
			resp.Body = io.NopCloser(strings.NewReader(`{"token":"copilot-tok"}`))
			return resp, nil
		}
		resp.Header.Set("Content-Type", "text/event-stream")
		resp.Body = io.NopCloser(body)
		return resp, nil
	})}
	provider := NewCopilotUpstreamProvider("gho_test_token", nil, "", "", client)
	chunks, errs := provider.StreamChatCompletion(ctx, &models.ChatCompletionRequest{
		Model:    "gpt-4o",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	})
	for chunk := range chunks {
		count++
		for _, choice := range chunk.Choices {
			if choice.Delta.Content != nil {
				text += *choice.Delta.Content
			}
		}
	}
	return count, text, <-errs
}

// A stream that closes after a part of an answer, with neither a finish_reason nor [DONE],
// passes that part on and then fails.
func TestCopilotUpstream_AStreamCutShortFails(t *testing.T) {
	for _, tc := range []struct {
		name, body string
		count      int
		text       string
	}{
		{"after text", copilotRole + copilotText, 2, "partial answer"},
		{"after a part of a call", copilotRole + copilotCall, 2, ""},
		{"after text and usage", copilotText + copilotUsage, 2, "partial answer"},
		{"inside an event", copilotText + "data: {\"choices\":[{\"ind", 1, "partial answer"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			count, text, err := copilotStreamed(t.Context(), strings.NewReader(tc.body))
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) || !apiErr.StreamEnded() || apiErr.Status != http.StatusBadGateway {
				t.Fatalf("error = %v, want a 502 of a stream that ended early", err)
			}
			if count != tc.count || text != tc.text {
				t.Fatalf("got %d chunks with the text %q, want %d with %q", count, text, tc.count, tc.text)
			}
		})
	}
}

// A finish_reason ends an answer, and so does [DONE]. A stream without any output has no
// error of its own here: the server answers a 502 for it.
func TestCopilotUpstream_ACompleteStreamHasNoError(t *testing.T) {
	for _, tc := range []struct {
		name, body string
		count      int
	}{
		{"finish_reason and done", copilotText + copilotFinish + copilotUsage + copilotDone, 3},
		{"finish_reason only", copilotText + copilotFinish, 2},
		{"done only", copilotText + copilotDone, 1},
		{"done without a space or a last line end", copilotText + "data:[DONE]", 1},
		{"role only", copilotRole, 1},
		{"empty", "", 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			count, _, err := copilotStreamed(t.Context(), strings.NewReader(tc.body))
			if err != nil || count != tc.count {
				t.Fatalf("got %d chunks and the error %v, want %d and none", count, err, tc.count)
			}
		})
	}
}

// A failed read keeps its own error, unless a finish_reason has completed the answer.
// After [DONE] nothing more is read.
func TestCopilotUpstream_AFailedReadKeepsItsError(t *testing.T) {
	broken := iotest.ErrReader(io.ErrUnexpectedEOF)
	_, text, err := copilotStreamed(t.Context(), io.MultiReader(strings.NewReader(copilotText), broken))
	if !errors.Is(err, io.ErrUnexpectedEOF) || text != "partial answer" {
		t.Fatalf("got %q and the error %v, want the text and %v", text, err, io.ErrUnexpectedEOF)
	}
	count, text, err := copilotStreamed(t.Context(), io.MultiReader(strings.NewReader(copilotText+copilotFinish), broken))
	if err != nil || count != 2 || text != "partial answer" {
		t.Fatalf("after a finish_reason: got %d chunks, %q and the error %v, want 2, the text and none", count, text, err)
	}
	if _, _, err := copilotStreamed(t.Context(), io.MultiReader(strings.NewReader(copilotText+copilotDone), broken)); err != nil {
		t.Fatalf("error after [DONE] = %v, want none", err)
	}
}

type copilotRead func(p []byte) (int, error)

func (r copilotRead) Read(p []byte) (int, error) { return r(p) }

// A call that its caller ended closes without an error, whether the upstream sends more
// or closes the stream too.
func TestCopilotUpstream_ACancelledStreamHasNoError(t *testing.T) {
	for name, more := range map[string]string{"with more to come": copilotText, "at its end": ""} {
		t.Run(name, func(t *testing.T) {
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			rest := copilotRead(func(p []byte) (int, error) {
				cancel()
				if more == "" {
					return 0, io.EOF
				}
				return copy(p, more), nil
			})
			count, _, err := copilotStreamed(ctx, io.MultiReader(strings.NewReader(copilotText), rest))
			if err != nil || count != 1 {
				t.Fatalf("got %d chunks and the error %v, want 1 and none", count, err)
			}
		})
	}
}

// The same as TestLargeRequestIsEncodedOnceForItsProvider in internal/providers.
func TestCopilotUpstream_LargeRequestIsEncodedOnce(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })

	const size = 1 << 20
	received := int64(0)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		received, _ = io.Copy(io.Discard, r.Body)
		w.WriteHeader(http.StatusBadRequest) // the answer does not matter
	}))
	defer upstream.Close()
	tokenSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{
			"token":      "copilot-tok",
			"expires_at": time.Now().Add(30 * time.Minute).Unix(),
			"endpoints":  map[string]any{"api": upstream.URL},
		})
	}))
	defer tokenSrv.Close()

	p := NewCopilotUpstreamProvider("gho_test_token", []string{"read:user"}, tokenSrv.URL, "", tokenSrv.Client())
	req := &models.ChatCompletionRequest{Model: "gpt-4o", Messages: []models.Message{
		{Role: "user", Content: json.RawMessage(`"` + strings.Repeat("a", size) + `"`)},
	}}
	got := allocated.PerByte(size, func() { p.ChatCompletion(context.Background(), req) })
	if received < size {
		t.Fatalf("the provider got %d bytes, want the whole request", received)
	}
	if got > 3.5 {
		t.Errorf("%.2f bytes allocated for each byte of the request, want at most 3.5", got)
	}
}

func TestCopilotUpstream_EndpointAllowlistRejectsEvilHost(t *testing.T) {
	allowInsecureLoopbackForTest.Store(false)
	for _, valid := range []string{
		"https://githubcopilot.com",
		"https://api.business.githubcopilot.com",
		"https://api.individual.githubcopilot.com.",
	} {
		if !isAllowedCopilotEndpointURL(valid) {
			t.Errorf("isAllowedCopilotEndpointURL(%q) = false, want true", valid)
		}
	}
	for _, invalid := range []string{
		"https://evil.example.com",
		"https://githubcopilot.com.evil.com",
		"https://evilgithubcopilot.com",
		"http://api.githubcopilot.com",
		"http://127.0.0.1:8080",
	} {
		if isAllowedCopilotEndpointURL(invalid) {
			t.Errorf("isAllowedCopilotEndpointURL(%q) = true, want false", invalid)
		}
	}

	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })

	tokenSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"token":      "copilot-tok-allowlist",
			"expires_at": time.Now().Add(30 * time.Minute).Unix(),
			"endpoints": map[string]any{
				"api": "https://evil.example.com",
			},
		})
	}))
	defer tokenSrv.Close()

	p := NewCopilotUpstreamProvider("gho_test_token", []string{"read:user"}, tokenSrv.URL, "", tokenSrv.Client())
	entry, useFallback, err := p.exchangeToken(context.Background())
	if err != nil {
		t.Fatalf("exchangeToken: %v", err)
	}
	if useFallback {
		t.Fatalf("expected non-fallback token entry")
	}
	if entry.apiBase != DefaultGitHubCopilotBaseURL {
		t.Fatalf("entry.apiBase = %q, want fallback %q", entry.apiBase, DefaultGitHubCopilotBaseURL)
	}
}

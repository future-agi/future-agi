package openai

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A stream that its server closes in good order is complete, with or without a finish
// reason and [DONE]. One that finished some of its choices and not the others is broken.
func TestStreamChatCompletionCleanEOFCompletes(t *testing.T) {
	cases := []struct {
		name       string
		body       string
		wantErr    bool
		wantChunks int
	}{
		{
			name:       "text_without_done_or_finish_reason",
			body:       "data: {\"id\":\"c1\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"}}]}\n\n",
			wantChunks: 1,
		},
		{
			name: "usage_is_the_last_chunk",
			body: "data: {\"id\":\"c1\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"}}]}\n\n" +
				"data: {\"id\":\"c1\",\"choices\":[],\"usage\":{\"prompt_tokens\":1,\"completion_tokens\":1,\"total_tokens\":2}}\n\n",
			wantChunks: 2,
		},
		{
			name:       "empty_stream_closes_cleanly_for_start_gate",
			body:       "",
			wantChunks: 0,
		},
		{
			name:       "legacy_function_call_without_done_or_finish_reason",
			body:       "data: {\"id\":\"c1\",\"choices\":[{\"index\":0,\"delta\":{\"function_call\":{\"name\":\"f\",\"arguments\":\"{\"}}}]}\n\n",
			wantChunks: 1,
		},
		{
			name: "finish_reason_without_done_succeeds",
			body: "data: {\"id\":\"c1\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"}}]}\n\n" +
				"data: {\"id\":\"c1\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n",
			wantChunks: 2,
		},
		{
			name: "done_sentinel_succeeds",
			body: "data: {\"id\":\"c1\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"}}]}\n\n" +
				"data: [DONE]\n\n",
			wantChunks: 1,
		},
		{
			name: "one_of_two_choices_finished_without_done",
			body: "data: {\"id\":\"c1\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"}},{\"index\":1,\"delta\":{\"content\":\"yo\"}}]}\n\n" +
				"data: {\"id\":\"c1\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n",
			wantErr:    true,
			wantChunks: 2,
		},
		{
			name: "both_choices_finished_without_done_succeeds",
			body: "data: {\"id\":\"c1\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"}},{\"index\":1,\"delta\":{\"content\":\"yo\"}}]}\n\n" +
				"data: {\"id\":\"c1\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n" +
				"data: {\"id\":\"c1\",\"choices\":[{\"index\":1,\"delta\":{},\"finish_reason\":\"length\"}]}\n\n",
			wantErr:    false,
			wantChunks: 3,
		},
		{
			name: "one_of_two_choices_finished_with_done_succeeds",
			body: "data: {\"id\":\"c1\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"}},{\"index\":1,\"delta\":{\"content\":\"yo\"}}]}\n\n" +
				"data: {\"id\":\"c1\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n" +
				"data: [DONE]\n\n",
			wantErr:    false,
			wantChunks: 2,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			gotChunks, gotErr := streamFromServer(t, func(w http.ResponseWriter) { _, _ = w.Write([]byte(tc.body)) })
			if gotChunks != tc.wantChunks {
				t.Errorf("got %d chunks, want %d", gotChunks, tc.wantChunks)
			}
			if tc.wantErr {
				if gotErr == nil {
					t.Fatalf("expected incomplete stream error, got nil")
				}
				var apiErr *models.APIError
				if !errors.As(gotErr, &apiErr) || apiErr.Status != http.StatusBadGateway {
					t.Errorf("error = %v, want a 502", gotErr)
				}
				if !strings.Contains(gotErr.Error(), "ended before completing") {
					t.Errorf("error = %q, want message containing %q", gotErr.Error(), "ended before completing")
				}
			} else if gotErr != nil {
				t.Fatalf("unexpected error: %v", gotErr)
			}
		})
	}
}

// A connection that breaks is still an error.
func TestStreamChatCompletionBrokenConnectionFails(t *testing.T) {
	gotChunks, gotErr := streamFromServer(t, func(w http.ResponseWriter) {
		_, _ = w.Write([]byte("data: {\"id\":\"c1\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"}}]}\n\n"))
		w.(http.Flusher).Flush()
		panic(http.ErrAbortHandler)
	})
	if gotChunks != 1 || gotErr == nil {
		t.Fatalf("got %d chunks and error %v, want 1 chunk and an error", gotChunks, gotErr)
	}
}

func streamFromServer(t *testing.T, answer func(http.ResponseWriter)) (chunksGot int, streamErr error) {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		answer(w)
	}))
	defer srv.Close()

	p, err := New("openai-eof-test", config.ProviderConfig{
		BaseURL: srv.URL,
		APIKey:  "test-key",
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer p.Close()

	chunks, errs := p.StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "gpt-4o",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
	})
	for range chunks {
		chunksGot++
	}
	for err := range errs {
		streamErr = err
	}
	return chunksGot, streamErr
}

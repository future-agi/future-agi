package gemini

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

// An error the upstream sends mid-stream must end the stream with that error.
// Skipped, or passed on as an ordinary chunk, it left a failed stream to read
// as a finished one, and the request was logged as a success.
func TestStreamChatCompletion_UpstreamErrorMidStreamEndsTheStream(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"hi\"}]}}]}\n\ndata: {\"error\":{\"code\":500,\"message\":\"backend exploded\",\"status\":\"INTERNAL\"}}\n\n")
	}))
	defer ts.Close()

	var req models.ChatCompletionRequest
	if err := json.Unmarshal([]byte(`{"model":"gemini-3.7-flash","stream":true,"messages":[{"role":"user","content":"hi"}]}`), &req); err != nil {
		t.Fatal(err)
	}
	chunks, errs := newTestProvider(t, ts.URL).StreamChatCompletion(context.Background(), &req)

	got := 0
	for range chunks {
		got++
	}
	err := <-errs
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		t.Fatalf("stream ended with %v after %d chunks, want the upstream's error", err, got)
	}
	if apiErr.Message != "backend exploded" || apiErr.Status < http.StatusInternalServerError {
		t.Errorf("error = %d %q, want a 5xx carrying %q", apiErr.Status, apiErr.Message, "backend exploded")
	}
	if got == 0 {
		t.Error("the chunks before the error were not delivered")
	}
}

func readChatStream(t *testing.T, body string) ([]models.StreamChunk, error) {
	t.Helper()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, body)
	}))
	defer ts.Close()

	req := basicRequest()
	req.Stream = true
	chunks, errs := newTestProvider(t, ts.URL).StreamChatCompletion(context.Background(), req)
	var got []models.StreamChunk
	for chunk := range chunks {
		got = append(got, chunk)
	}
	return got, <-errs
}

func TestStreamChatCompletion_ErrorEventData(t *testing.T) {
	const failure = `"error":{"code":500,"message":"backend busy","status":"INTERNAL"}}`
	const later = "data: " + `{"candidates":[{"content":{"parts":[{"text":"later"}]}}]}` + "\n\n"
	for _, tc := range []struct {
		name string
		body string
	}{
		{"no space", "data:{" + failure + "\n\n"},
		{"multiple fields", "data: {\r\n: heartbeat\r\nevent: message\r\ndata: " + failure + "\r\n\r\n"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			chunks, err := readChatStream(t, tc.body+later)
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) || apiErr.Status != http.StatusBadGateway || apiErr.Message != "backend busy" {
				t.Fatalf("expected the upstream error, got %v", err)
			}
			if apiErr.Code != "provider_INTERNAL" {
				t.Errorf("expected error code provider_INTERNAL, got %+v", *apiErr)
			}
			if len(chunks) != 0 {
				t.Fatalf("received %d chunks after the error", len(chunks))
			}
		})
	}
}

func TestStreamChatCompletion_ChunkEventData(t *testing.T) {
	const body = ": heartbeat\n\n" +
		`data:{"candidates":[{"content":{"parts":[{"text":"one"}]}}]}` + "\n\n" +
		`data: {"candidates":` + "\r\nid: 2\r\n" +
		`data:[{"content":{"parts":[{"text":"two"}]},"finishReason":"STOP"}]}`
	chunks, err := readChatStream(t, body)
	if err != nil || len(chunks) != 2 {
		t.Fatalf("expected two chunks through EOF, got %d, error %v", len(chunks), err)
	}
	for i, want := range []string{"one", "two"} {
		choices := chunks[i].Choices
		if len(choices) != 1 || choices[0].Delta.Content == nil || *choices[0].Delta.Content != want {
			t.Errorf("chunk %d = %+v, want text %q", i, choices, want)
		}
	}
}

func TestStreamChatCompletion_EventDataLimit(t *testing.T) {
	// Both fields fit individually. Their joining newline exceeds the limit.
	field := "data:" + strings.Repeat("x", maxStreamData/2) + "\n"
	chunks, err := readChatStream(t, field+field+"\n")
	if err == nil || !strings.Contains(err.Error(), "exceeds 32 MiB") || len(chunks) != 0 {
		t.Fatalf("expected a size error and no chunks, got %v and %d chunks", err, len(chunks))
	}
}

// A Vertex error event split over several data lines still goes through the
// redacting parser: the echoed bearer token is withheld and a 401 drops the
// rejected token. A prefix check on the joined data would miss this event.
func TestStreamChatCompletion_VertexMultiLineErrorEventWithheld(t *testing.T) {
	const (
		token1        = "ya29.a0VertexMultiLineToken/One-0001"
		token2        = "ya29.a0VertexMultiLineToken/Two-0002"
		upstreamNoise = "vertex-multiline-detail-marker"
	)
	logs := captureGeminiLogs(t)
	_, metaHits := newVertexMetadataServer(t, func(hit int32) string {
		if hit == 1 {
			return token1
		}
		return token2
	})

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		tok := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		_, _ = io.WriteString(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"partial\"}]}}]}\n\n")
		_, _ = io.WriteString(w, "data: {\r\n: heartbeat\r\ndata:  \"error\": {\"code\": 401,\r\n"+
			"data: \"message\": \"midstream revoked "+tok+" ("+upstreamNoise+")\",\r\n"+
			"data: \"status\": \"UNAUTHENTICATED\"}}\r\n\r\n")
	}))
	defer upstream.Close()

	p := newVertexProviderWithMetadata(t, upstream)
	chunks, errs := p.StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "gemini-2.5-flash",
		Stream:   true,
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	})
	gotChunks := 0
	for range chunks {
		gotChunks++
	}
	err := <-errs
	if gotChunks != 1 {
		t.Errorf("got %d chunks before the error event, want 1", gotChunks)
	}
	assertWithheldRejection(t, err, http.StatusUnauthorized, logs(), token1, upstreamNoise)
	if got := p.tokenProvider.Token(); got != token2 || metaHits.Load() != 2 {
		t.Errorf("multi-line 401 event did not invalidate the token: next token=%q hits=%d", got, metaHits.Load())
	}
}

package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestGeminiStreamEmptyMalformedFunctionCall(t *testing.T) {
	const (
		expectedFinishReason       = "other"
		expectedNativeFinishReason = "MALFORMED_FUNCTION_CALL"
		upstreamFrame              = `{"candidates":[{"content":{"role":"model","parts":[]},"finishReason":"` + expectedNativeFinishReason + `"}],"usageMetadata":{"promptTokenCount":12,"totalTokenCount":12}}`
		requestBody                = `{"model":"gemini-3.7-flash","messages":[{"role":"user","content":"call tool"}],"stream":true}`
	)

	upstream := httptest.NewServer(http.HandlerFunc(func(writer http.ResponseWriter, request *http.Request) {
		writer.Header().Set("Content-Type", "text/event-stream")
		_, _ = fmt.Fprintf(writer, "data: %s\n\n", upstreamFrame)
	}))
	defer upstream.Close()

	gateway := streamingServer(t, upstream.URL)
	request := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(requestBody))
	request.Header.Set("Content-Type", "application/json")
	recorder := httptest.NewRecorder()
	gateway.httpServer.Handler.ServeHTTP(recorder, request)

	body := recorder.Body.String()
	if recorder.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d; body = %s", recorder.Code, http.StatusOK, body)
	}

	foundFinishChunk := false
	for _, line := range strings.Split(body, "\n") {
		payload, ok := strings.CutPrefix(strings.TrimSuffix(line, "\r"), "data: ")
		if !ok || payload == "[DONE]" {
			continue
		}
		var chunk struct {
			Choices []struct {
				FinishReason       *string `json:"finish_reason"`
				NativeFinishReason *string `json:"native_finish_reason"`
			} `json:"choices"`
		}
		if err := json.Unmarshal([]byte(payload), &chunk); err != nil {
			t.Fatalf("unmarshal SSE chunk %q: %v", payload, err)
		}
		for _, choice := range chunk.Choices {
			if choice.FinishReason == nil {
				continue
			}
			if *choice.FinishReason != expectedFinishReason {
				t.Errorf("finish_reason = %q, want %q; body = %s", *choice.FinishReason, expectedFinishReason, body)
			}
			if choice.NativeFinishReason == nil || *choice.NativeFinishReason != expectedNativeFinishReason {
				t.Errorf("native_finish_reason = %v, want %q; body = %s", choice.NativeFinishReason, expectedNativeFinishReason, body)
			}
			foundFinishChunk = true
		}
	}
	if !foundFinishChunk {
		t.Fatalf("expected SSE chunk with finish_reason %q and native_finish_reason %q; body = %s", expectedFinishReason, expectedNativeFinishReason, body)
	}
}

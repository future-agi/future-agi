package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// Relayed Assistants and Vector Stores responses carry the upstream's
// timing and version headers, but not the provider account's organization,
// and their x-request-id is the gateway's own request id.
func TestAssistantsAndVectorStoresResponsesCarryOnlyGatewayIdentity(t *testing.T) {
	const runQueued = `{"id":"run_1","object":"thread.run","status":"queued","model":"gpt-4o","usage":null}`
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		w.Header().Set("openai-organization", "org-upstream-account")
		w.Header().Set("x-request-id", "req_upstream_1")
		w.Header().Set("openai-version", "2020-10-01")
		w.Header().Set("openai-processing-ms", "12")
		switch {
		case strings.Contains(string(body), `"stream":true`):
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			io.WriteString(w, "event: thread.run.created\ndata: "+runQueued+"\n\nevent: done\ndata: [DONE]\n\n")
		case strings.HasSuffix(r.URL.Path, "/runs"):
			io.WriteString(w, runQueued)
		default:
			io.WriteString(w, `{"data":[]}`)
		}
	}))
	t.Cleanup(upstream.Close)
	gateway := streamingGateway(t, upstream.URL)

	for _, route := range []struct{ name, method, path, body string }{
		{"assistants list", http.MethodGet, "/v1/assistants", ""},
		{"run create", http.MethodPost, "/v1/threads/thread_1/runs", `{"assistant_id":"asst_1"}`},
		{"run create streamed", http.MethodPost, "/v1/threads/thread_1/runs", `{"assistant_id":"asst_1","stream":true}`},
		{"vector store get", http.MethodGet, "/v1/vector_stores/vs_1", ""},
		{"vector store search", http.MethodPost, "/v1/vector_stores/vs_1/search", `{"query":"q"}`},
	} {
		t.Run(route.name, func(t *testing.T) {
			req, err := http.NewRequest(route.method, gateway+route.path, strings.NewReader(route.body))
			if err != nil {
				t.Fatal(err)
			}
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("Authorization", "Bearer k")
			resp, err := http.DefaultClient.Do(req)
			if err != nil {
				t.Fatal(err)
			}
			defer resp.Body.Close()
			io.Copy(io.Discard, resp.Body)

			if resp.StatusCode != http.StatusOK {
				t.Fatalf("status = %d, want 200", resp.StatusCode)
			}
			if got := resp.Header.Get("openai-organization"); got != "" {
				t.Errorf("openai-organization = %q, want it absent", got)
			}
			gatewayID := resp.Header.Get("x-agentcc-request-id")
			if gatewayID == "" {
				t.Fatal("x-agentcc-request-id missing")
			}
			if got := resp.Header.Get("x-request-id"); got != gatewayID {
				t.Errorf("x-request-id = %q, want the gateway's request id %q", got, gatewayID)
			}
			if got := resp.Header.Get("openai-version"); got != "2020-10-01" {
				t.Errorf("openai-version = %q, want the upstream's", got)
			}
			if got := resp.Header.Get("openai-processing-ms"); got != "12" {
				t.Errorf("openai-processing-ms = %q, want the upstream's", got)
			}
		})
	}
}

package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// A provider that opens a stream and then refuses the request in its first
// event gives the caller that refusal, not a provider outage to retry.
func TestStreamThatStartsWithABadRequestIsA400(t *testing.T) {
	for _, tc := range []struct {
		name, event string
		status      int
		want        string
	}{
		{"named type", `{"error":{"message":"Failed to generate JSON","type":"invalid_request_error","code":"json_validate_failed"}}`, 400, "json_validate_failed"},
		{"numeric code", `{"error":{"message":"Input is too long","code":400}}`, 400, "Input is too long"},
		{"provider failure", `{"error":{"message":"overloaded","type":"server_error"}}`, 502, "overloaded"},
		{"refused key", `{"error":{"message":"Incorrect API key","type":"invalid_request_error","code":"invalid_api_key"}}`, 502, "error"},
		{"refused key as a 400", `{"error":{"message":"API key not valid. Please pass a valid API key.","code":400}}`, 502, "provider_auth_failed"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				_, _ = io.WriteString(w, "data: "+tc.event+"\n\n")
			}))
			t.Cleanup(up.Close)
			cfg := config.DefaultConfig()
			cfg.Providers = map[string]config.ProviderConfig{"openai": {APIFormat: "openai", BaseURL: up.URL, Models: []string{"m"}}}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatal(err)
			}
			srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
			releaseTestServer(t, srv)
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"m","stream":true,"messages":[{"role":"user","content":"hi"}]}`))
			req.Header.Set("Content-Type", "application/json")
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)
			if w.Code != tc.status || !strings.Contains(w.Body.String(), tc.want) {
				t.Fatalf("status %d, body %s; want %d with %q", w.Code, w.Body, tc.status, tc.want)
			}
		})
	}
}

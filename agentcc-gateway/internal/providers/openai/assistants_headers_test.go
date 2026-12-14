package openai

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"
)

// The headers Assistants and Vector Stores calls hand back leave out the
// provider account's organization and keep the ones the gateway relays or
// logs.
func TestAssistantsAndVectorStoresCallsLeaveOutTheAccountOrganization(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("openai-organization", "org-upstream-account")
		w.Header().Set("x-request-id", "req_upstream_1")
		w.Header().Set("openai-version", "2020-10-01")
		w.Header().Set("openai-processing-ms", "12")
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, `{"data":[]}`)
	}))
	defer ts.Close()
	p := newTestProvider(t, ts.URL)
	ctx := context.Background()

	calls := map[string]func() (http.Header, error){
		"assistants": func() (http.Header, error) {
			_, _, h, err := p.ProxyAssistantsRequest(ctx, http.MethodGet, "/v1/assistants", nil, nil)
			return h, err
		},
		"assistants stream": func() (http.Header, error) {
			stream, _, h, err := p.StreamAssistantsRequest(ctx, http.MethodPost, "/v1/threads/thread_1/runs", []byte(`{"stream":true}`), nil)
			if stream != nil {
				io.Copy(io.Discard, stream)
				stream.Close()
			}
			return h, err
		},
		"vector stores": func() (http.Header, error) {
			_, _, h, err := p.ProxyVectorStoresRequest(ctx, http.MethodGet, "/v1/vector_stores", nil, nil)
			return h, err
		},
	}
	for name, call := range calls {
		t.Run(name, func(t *testing.T) {
			h, err := call()
			if err != nil {
				t.Fatalf("call: %v", err)
			}
			if got := h.Get("openai-organization"); got != "" {
				t.Errorf("openai-organization = %q, want it left out", got)
			}
			for key, want := range map[string]string{
				"x-request-id":         "req_upstream_1",
				"openai-version":       "2020-10-01",
				"openai-processing-ms": "12",
			} {
				if got := h.Get(key); got != want {
					t.Errorf("%s = %q, want %q", key, got, want)
				}
			}
		})
	}
}

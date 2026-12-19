package middleware

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

type gateRefusal struct {
	method, path, traceID, requestID string
	status                           int
	code                             string
}

type recordingGateObserver struct{ seen []gateRefusal }

func (o *recordingGateObserver) ObserveGateRefusal(r *http.Request, traceID string, err *models.APIError) {
	o.seen = append(o.seen, gateRefusal{r.Method, r.URL.Path, traceID, models.GetRequestID(r.Context()), err.Status, err.Code})
}

// TH-15426: the key gate's refusals never reach the pipeline, so the gate
// tells an observer about each one, with the status it answered.
func TestKeyGateRefusalsReachObserver(t *testing.T) {
	keyStore := auth.NewKeyStore(config.AuthConfig{Keys: []config.AuthKeyConfig{
		{Name: "open", Key: "sk-agentcc-open-key"},
		{Name: "pinned", Key: "sk-agentcc-pinned-key", AllowedIPs: []string{"10.9.9.9/32"}},
	}})
	observer := &recordingGateObserver{}
	served := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) })
	handler := RequestID(ObserveGateRefusals(observer)(KeyAuth(keyStore, true, nil, testGatedRoots()...)(served)))

	for _, tc := range []struct {
		name, key string
		want      int
		observed  bool
	}{
		{"unknown key", "sk-agentcc-unknown", http.StatusUnauthorized, true},
		{"missing key", "", http.StatusUnauthorized, true},
		{"key's allowed_ips", "sk-agentcc-pinned-key", http.StatusForbidden, true},
		{"accepted key", "sk-agentcc-open-key", http.StatusOK, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			observer.seen = nil
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
			req.RemoteAddr = "192.0.2.10:5555"
			if tc.key != "" {
				req.Header.Set("Authorization", "Bearer "+tc.key)
			}
			rec := httptest.NewRecorder()
			handler.ServeHTTP(rec, req)
			if rec.Code != tc.want {
				t.Fatalf("status = %d, want %d", rec.Code, tc.want)
			}
			if !tc.observed {
				if len(observer.seen) != 0 {
					t.Fatalf("an accepted request was reported as refused: %+v", observer.seen)
				}
				return
			}
			if len(observer.seen) != 1 {
				t.Fatalf("observer saw %d refusals, want 1", len(observer.seen))
			}
			got := observer.seen[0]
			t.Logf("observed gate refusal: %+v", got)
			if got.status != tc.want || got.method != http.MethodPost || got.path != "/v1/chat/completions" {
				t.Fatalf("observed %+v, want status %d on POST /v1/chat/completions", got, tc.want)
			}
			if got.traceID == "" || got.traceID != rec.Header().Get("x-agentcc-trace-id") {
				t.Fatalf("trace id = %q, response header %q", got.traceID, rec.Header().Get("x-agentcc-trace-id"))
			}
			if got.requestID == "" || got.requestID != rec.Header().Get("x-agentcc-request-id") {
				t.Fatalf("request id = %q, response header %q", got.requestID, rec.Header().Get("x-agentcc-request-id"))
			}
		})
	}
}

func TestObserveGateRefusalsNilObserver(t *testing.T) {
	next := http.HandlerFunc(func(http.ResponseWriter, *http.Request) {})
	if got := ObserveGateRefusals(nil)(next); got == nil {
		t.Fatal("nil observer dropped the handler")
	}
}

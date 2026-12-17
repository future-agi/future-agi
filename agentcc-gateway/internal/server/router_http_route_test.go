package server

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// TH-15426: trace spans read the matched route pattern, never the raw path,
// so a path parameter never becomes a span attribute.
func TestRouterAttachesMatchedRouteToContext(t *testing.T) {
	var got models.HTTPRoute
	var ok bool
	capture := func(w http.ResponseWriter, r *http.Request) {
		got, ok = models.HTTPRouteFrom(r.Context())
		w.WriteHeader(http.StatusOK)
	}
	rt := NewRouter()
	rt.Handle("POST", "/v1/chat/completions", capture)
	rt.Handle("GET", "/v1/files/{file_id}", capture)

	for _, tc := range []struct{ method, path, wantRoute string }{
		{"POST", "/v1/chat/completions", "/v1/chat/completions"},
		{"GET", "/v1/files/file-abc123", "/v1/files/{file_id}"},
	} {
		got, ok = models.HTTPRoute{}, false
		rt.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest(tc.method, tc.path, nil))
		if !ok || got.Method != tc.method || got.Route != tc.wantRoute {
			t.Fatalf("%s %s: route = %+v (ok=%v), want %s %s", tc.method, tc.path, got, ok, tc.method, tc.wantRoute)
		}
	}
}

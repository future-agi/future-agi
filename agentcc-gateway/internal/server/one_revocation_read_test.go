package server

import (
	"context"
	"net/http"
	"sync/atomic"
	"testing"
)

// The gate, the inspection dispatch and the pipeline each authenticate the
// caller's key. Together they read the shared revocation state once.
func TestOneRequestReadsTheRevocationStateOnce(t *testing.T) {
	for _, c := range []struct{ path, body string }{
		{"/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":"hello"}]}`},
		{"/v1/responses", `{"model":"gpt-5.5","input":"hello"}`},
		{"/v1/embeddings", `{"model":"text-embedding-3-small","input":"hello"}`},
	} {
		t.Run(c.path, func(t *testing.T) {
			srv, _, _ := routeR2Server(t, routeR2Options{})
			var reads atomic.Int64
			var revoked atomic.Bool
			srv.handlers.keyStore.SetRevocationIdentityCheck(func(context.Context, string, string) (bool, error) {
				reads.Add(1)
				return revoked.Load(), nil
			})
			if w := routeR2Send(srv, c.path, c.body, "a"); w.Code != http.StatusOK {
				t.Fatalf("status = %d: %s", w.Code, w.Body)
			}
			if n := reads.Load(); n != 1 {
				t.Fatalf("one request read the revocation state %d times, want 1", n)
			}
			revoked.Store(true)
			if w := routeR2Send(srv, c.path, c.body, "a"); w.Code != http.StatusUnauthorized {
				t.Fatalf("next request after a revoke: status = %d, want 401: %s", w.Code, w.Body)
			}
		})
	}
}

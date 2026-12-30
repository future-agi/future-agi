package server

import (
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/genaifmt"
	"github.com/futureagi/agentcc-gateway/internal/httppath"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
)

// serveGoogleV1 serves a call of Google's API under /v1 as the same call under
// /v1beta (middleware.GenAIRoot). An SDK of Google's asks for the version its
// user names, and for one of its own choice when they name none: google-genai 3
// asks for v1. Only a POST on /v1/models/<model>:<action> with an action of
// Google's is such a call; no other API served here has that path. It stands in
// front of every gate, so each of them judges the request, and reads its key, as
// one on Google's API.
func serveGoogleV1(next http.Handler) http.Handler {
	const models = "/models/"
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		root := ""
		for _, candidate := range []string{"/v1", "/v1alpha"} {
			if strings.HasPrefix(r.URL.Path, candidate+models) {
				root = candidate
				break
			}
		}
		if root != "" {
			name, ok := strings.CutPrefix(r.URL.Path, root+models)
			if ok && r.Method == http.MethodPost && httppath.Canonical(r.URL.Path) == r.URL.Path {
				if _, _, err := genaifmt.ExtractModelFromPath(name); err == nil {
					served := *r.URL
					served.Path = middleware.GenAIRoot + strings.TrimPrefix(r.URL.Path, root)
					if escaped, ok := strings.CutPrefix(r.URL.RawPath, root); ok {
						served.RawPath = middleware.GenAIRoot + escaped
					}
					r = r.WithContext(r.Context()) // a copy: the caller's request keeps its URL
					r.URL = &served
				}
			}
		}
		next.ServeHTTP(w, r)
	})
}

package server

import (
	"context"
	"crypto/rand"
	"crypto/rsa"
	"crypto/x509"
	"encoding/pem"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A licence token authorizes synchronous requests only. A licence-authorized
// request cannot queue an async job, so the async worker never has to decide
// provider eligibility for a licence-authorized caller.
func TestAsyncSubmitRefusedForLicenceAuthorizedRequest(t *testing.T) {
	privateKey, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	der, _ := x509.MarshalPKIXPublicKey(&privateKey.PublicKey)
	publicPEM := string(pem.EncodeToMemory(&pem.Block{Type: "PUBLIC KEY", Bytes: der}))
	token := signLicenceToken(t, privateKey, []string{"turing"}, []string{"turing_small"})

	var licensed context.Context
	middleware.LicenseAuth(config.LicenseAuthConfig{Enabled: true, PublicKey: publicPEM}, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		licensed = r.Context()
	})).ServeHTTP(httptest.NewRecorder(), func() *http.Request {
		r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"turing_small"}`))
		r.Header.Set("Authorization", "Bearer "+token)
		return r
	}())
	if licensed == nil || !middleware.IsLicenseAuthorized(licensed) {
		t.Fatal("could not obtain a licence-authorized context")
	}

	// The request also carries a key the store accepts, so only the licence
	// can be the reason it is refused.
	h := asyncCallerHandlers()
	r := asyncCallerRequest(http.MethodPost, "", "synthetic-a").WithContext(licensed)
	r.Header.Set("x-agentcc-async", "true")
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Request = &models.ChatCompletionRequest{Model: "turing_small"}
	w := httptest.NewRecorder()

	if !h.AsyncMiddleware(w, r, rc, nil, nil, 0) || (w.Code != http.StatusUnauthorized && w.Code != http.StatusBadRequest) {
		t.Fatalf("licence-authorized async submit: handled with %d: %s", w.Code, w.Body.String())
	}
	if h.asyncStore.Count() != 0 {
		t.Fatalf("a job was queued for a licence-authorized request: count=%d", h.asyncStore.Count())
	}

	// Without the licence context the same key queues a job.
	asyncCallerSubmit(t, asyncCallerHandlers(), "synthetic-a")
}

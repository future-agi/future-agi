package auth

import (
	"context"
	"testing"
	"time"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A principal past its expiry gets the key gate's answer for a credential that
// authenticates nothing (middleware.ErrUnauthorizedKey), the answer the gate
// gives an inactive delegated principal, never an answer of its own that
// tells the credential exists.
func TestPlugin_ExpiredPrincipalGetsTheKeyGateAnswer(t *testing.T) {
	ctx := authpkg.WithDelegatedPrincipal(context.Background(), authpkg.EnvelopeClaims{
		ID: "expired-grant", Kind: "playground", Org: "org-1", User: "user-1", Workspace: "-",
		Exp: time.Now().Add(-time.Minute).Unix(),
	}, "synthetic-grant")
	p := New(newTestKeyStore(), true)

	rc := models.AcquireRequestContext()
	defer rc.Release()

	result := p.ProcessRequest(ctx, rc)
	if result.Error == nil {
		t.Fatal("an expired principal was admitted")
	}
	reason := func(e *models.APIError) string {
		m, _ := e.Metadata.(map[string]string)
		return m["reason"]
	}
	got, want := result.Error, middleware.ErrUnauthorizedKey("")
	if got.Status != want.Status || got.Type != want.Type || got.Code != want.Code ||
		got.Message != want.Message || reason(got) != reason(want) || reason(want) == "" {
		t.Fatalf("expired principal: %d %s %s %q %v; want the key gate's %d %s %s %q %v",
			got.Status, got.Type, got.Code, got.Message, got.Metadata,
			want.Status, want.Type, want.Code, want.Message, want.Metadata)
	}
}

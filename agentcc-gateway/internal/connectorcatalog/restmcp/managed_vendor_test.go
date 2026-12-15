package restmcp

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

func TestCompileAndExtractManagedVendorCredential(t *testing.T) {
	spec, err := compileCredential("brave-search", []string{"search.brave.com"}, manifest.Auth{
		Kind: manifest.AuthManagedVendor,
	})
	if err != nil {
		t.Fatalf("compileCredential(managed_vendor): %v", err)
	}
	if !spec.bearer {
		t.Fatalf("expected managed_vendor spec to accept bearer platform credential")
	}

	// Request with platform bearer key succeeds and scrubs the secret.
	req := httptest.NewRequest(http.MethodPost, "https://connectors.test/brave-search/mcp", nil)
	req.Header.Set("Authorization", "Bearer BSA-managed-platform-key-12345")
	cred, ch := spec.extract(req)
	if ch != nil || cred == nil {
		t.Fatalf("extract with bearer failed: cred=%v challenge=%+v", cred, ch)
	}
	if got := cred.header.Get("Authorization"); got != "Bearer BSA-managed-platform-key-12345" {
		t.Fatalf("Authorization = %q", got)
	}
	if scrubbed := cred.scrub("leak BSA-managed-platform-key-12345 here"); scrubbed != "leak [redacted] here" {
		t.Fatalf("scrub did not redact managed key: %q", scrubbed)
	}

	// Missing bearer fails closed with a challenge.
	reqNoAuth := httptest.NewRequest(http.MethodPost, "https://connectors.test/brave-search/mcp", nil)
	if cred, ch := spec.extract(reqNoAuth); cred != nil || ch == nil {
		t.Fatalf("expected challenge when Authorization header missing, got cred=%v ch=%+v", cred, ch)
	}
}

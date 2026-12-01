package server

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// providerACLCases drive the post-routing provider checks: the chat,
// completions and speech handlers call keyAllowsProvider, the decision handler calls
// checkDecisionProviderACL. "" means the key has no provider list.
var providerACLCases = []struct {
	name     string
	allowed  string
	provider string
	want     bool
}{
	{"no list", "", "openai", true},
	{"exact", "openai", "openai", true},
	{"exact miss", "openai", "anthropic", false},
	{"exact list", "openai,anthropic", "anthropic", true},
	{"exact is not a prefix match", "openai", "openai-compat", false},
	{"glob", "azure-*", "azure-eastus", true},
	{"glob miss", "azure-*", "openai", false},
	{"exclude only", "-openai", "anthropic", true},
	{"exclude only denies its match", "-openai", "openai", false},
	{"exclude wins over glob", "*,-openai", "openai", false},
	{"exclude wins over exact", "openai,-openai", "openai", false},
	{"exclude glob", "*,-azure-*", "azure-westus", false},
	{"list with blanks only fails closed", " , ", "openai", false},
}

func providerACLContext(allowed, provider string) *models.RequestContext {
	rc := models.AcquireRequestContext()
	rc.Provider = provider
	if allowed != "" {
		rc.Metadata["auth_allowed_providers"] = allowed
	}
	return rc
}

func TestKeyAllowsProviderPatterns(t *testing.T) {
	for _, tc := range providerACLCases {
		t.Run(tc.name, func(t *testing.T) {
			rc := providerACLContext(tc.allowed, tc.provider)
			defer rc.Release()
			if got := keyAllowsProvider(rc, tc.provider); got != tc.want {
				t.Errorf("keyAllowsProvider(%q) with %q = %v, want %v", tc.provider, tc.allowed, got, tc.want)
			}
		})
	}
}

func TestCheckDecisionProviderACLPatterns(t *testing.T) {
	for _, tc := range providerACLCases {
		t.Run(tc.name, func(t *testing.T) {
			rc := providerACLContext(tc.allowed, tc.provider)
			defer rc.Release()
			err := checkDecisionProviderACL(rc)
			if tc.want && err != nil {
				t.Fatalf("provider %q with %q: unexpected error %v", tc.provider, tc.allowed, err)
			}
			if !tc.want && err == nil {
				t.Fatalf("provider %q with %q: expected a 403", tc.provider, tc.allowed)
			}
		})
	}

	// Internal keys skip the check, whatever the list says.
	rc := providerACLContext("-openai", "openai")
	defer rc.Release()
	rc.Metadata["key_type"] = "internal"
	if err := checkDecisionProviderACL(rc); err != nil {
		t.Fatalf("internal key: unexpected error %v", err)
	}
}

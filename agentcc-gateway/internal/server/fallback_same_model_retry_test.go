package server

import (
	"net/http"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestProviderOnlyFallbackRefusalRecoversWithoutLaterEntry(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		// Both firstFallbackHost and "shared" serve the SAME fallback model
		// "fallback", and the chain has NO later fallback model. When the
		// caller's role permits only "shared", resolution must retry the same
		// model on "shared" instead of failing after firstFallbackHost is refused.
		srv, gateway, first, shared := newTwoHostFallbackServerWith(
			t, stream, orgChains, false,
			[]string{"fallback"},
			func(cfg *config.Config) {
				sharedCfg := cfg.Providers["shared"]
				sharedCfg.Models = []string{"fallback"}
				cfg.Providers["shared"] = sharedCfg
			},
		)
		withRolePermissions(srv, "models:missing", "models:fallback", "providers:shared")

		status, body := probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
		if status != http.StatusOK || !strings.Contains(body, "served:fallback") {
			t.Fatalf("status=%d body=%s, want same-model fallback answer from permitted provider", status, body)
		}
		if got := first.served(); len(got) != 0 {
			t.Fatalf("refused provider served %v, want none", got)
		}
		if got := shared.served(); !slices.Equal(got, []string{"fallback"}) {
			t.Fatalf("permitted provider served %v, want [fallback]", got)
		}
	})
}

func TestRegistryFallbackExclusionPreservesCatalogueOnlyRule(t *testing.T) {
	srv, _, _, _ := newTwoHostFallbackServerWith(
		t, false, false, false,
		[]string{"shared/unlisted-model"},
		nil,
	)

	// With API keys enforced (srv.handlers.keyStore != nil), an excluded lookup
	// must still reject a provider/model that neither the provider nor the
	// catalogue knows about.
	if _, err := srv.handlers.resolveRegistryModelExcluding("shared/unlisted-model", map[string]bool{firstFallbackHost: true}); err == nil {
		t.Fatal("expected unknown provider/model to be rejected under catalogue-only rule")
	}

	// A model declared by the remaining provider still resolves when the other
	// provider is excluded.
	res, err := srv.handlers.resolveRegistryModelExcluding("shared/allowed-fallback", map[string]bool{firstFallbackHost: true})
	if err != nil {
		t.Fatalf("expected listed provider/model to resolve, got error: %v", err)
	}
	if res.Provider.ID() != "shared" {
		t.Errorf("resolved provider = %q, want shared", res.Provider.ID())
	}

	// Same-model resolution across two providers still skips the excluded one.
	srv2, _, _, _ := newTwoHostFallbackServerWith(
		t, false, false, false,
		[]string{"fallback"},
		func(cfg *config.Config) {
			sharedCfg := cfg.Providers["shared"]
			sharedCfg.Models = []string{"fallback"}
			cfg.Providers["shared"] = sharedCfg
		},
	)
	res2, err := srv2.handlers.resolveRegistryModelExcluding("fallback", map[string]bool{firstFallbackHost: true})
	if err != nil {
		t.Fatalf("expected second provider for fallback to resolve, got error: %v", err)
	}
	if res2.Provider.ID() != "shared" {
		t.Errorf("resolved provider = %q, want shared", res2.Provider.ID())
	}
}

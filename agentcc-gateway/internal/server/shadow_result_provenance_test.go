package server

import (
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

const shadowProvenanceKey = "synthetic-shadow-provenance-probe"

// Captured shadow results carry the authenticated key and organization
// metadata from the mirrored request so downstream ingestion can verify
// organization ownership.
func TestMirrorCaptureRecordsRequestProvenance(t *testing.T) {
	var witness, mirrored lockedFallbackWitness
	mirror := lockedFallbackUpstream(t, "mirror", &mirrored)
	srv, gateway := orgOnlyLockGateway(t, &witness, nil, func(cfg *config.Config) {
		pA := cfg.Providers["a"]
		pA.Models = append(pA.Models, "backup-model")
		cfg.Providers["a"] = pA
		cfg.Auth.Keys = append(cfg.Auth.Keys, config.AuthKeyConfig{
			Name:     "synthetic-shadow-provenance",
			Key:      shadowProvenanceKey,
			KeyType:  "internal",
			Metadata: map[string]string{"org_id": "synthetic-org"},
		})
		cfg.Providers["mirror"] = config.ProviderConfig{
			BaseURL:   mirror.URL,
			APIFormat: "openai",
			APIKey:    "synthetic-operator-mirror",
			Models:    []string{"synthetic-mirror-model"},
		}
		cfg.Routing.Mirror = config.MirrorConfig{
			Enabled:        true,
			CaptureResults: true,
			Rules: []config.MirrorRule{{
				SourceModel:    "*",
				TargetProvider: "mirror",
				TargetModel:    "synthetic-mirror-model",
				SampleRate:     1,
				ExperimentID:   "exp-prov-1",
			}},
		}
	})

	lock := http.Header{"X-Agentcc-Provider-Lock": {"a"}}
	status, body, _ := adaptiveHTTPResponse(t, gateway, "backup-model", shadowProvenanceKey, false, lock)
	if status != http.StatusOK || !strings.Contains(body, "synthetic locked backup") {
		t.Fatalf("request not served: status=%d body=%s", status, body)
	}

	store := srv.handlers.mirror.Load().Store
	if store == nil {
		t.Fatal("expected mirror store to be initialized when CaptureResults is true")
	}
	deadline := time.Now().Add(5 * time.Second)
	for store.Len() == 0 && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	results := store.DrainAll()
	if len(results) != 1 {
		t.Fatalf("captured %d shadow results, want 1", len(results))
	}
	got := results[0]
	if got.ExperimentID != "exp-prov-1" {
		t.Errorf("experiment_id=%q, want exp-prov-1", got.ExperimentID)
	}
	if got.AuthKeyID == "" {
		t.Error("expected non-empty auth_key_id on captured shadow result")
	}
	if got.OrgID != "synthetic-org" || got.KeyOrgID != "synthetic-org" {
		t.Errorf("org_id=%q key_org_id=%q, want both synthetic-org", got.OrgID, got.KeyOrgID)
	}
}

package server

import (
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// mirrorScopeKey is an internal key, which is mirrored, whose provider and
// model allow-lists each case sets.
const mirrorScopeKey = "synthetic-internal-scoped-probe"

// A request is mirrored only to a provider and model its key may use. Each
// case's key is an internal key with its own allow-lists, locked to the
// operator's a. A case that must not be mirrored is followed by the fixture's
// internal key, which has no allow-lists, as a control: once the control's
// mirrored request has arrived, one of the case would have had time to arrive
// too, so exactly one mirrored request is expected either way.
//
// A case with groupModels configures one model access group listing those
// models and names it in the key's access_groups; the request's own model is
// in the group either way, so the request is served.
func TestMirrorFollowsKeyAllowLists(t *testing.T) {
	for _, tc := range []struct {
		name        string
		providers   []string
		models      []string
		groupModels []string // models of the key's one access group; nil sets no groups
		targetModel string   // the mirror rule's target model; empty keeps the request's
		mirrored    bool
	}{
		{name: "providers-exclude-mirror", providers: []string{"a"}},
		{name: "providers-include-mirror", providers: []string{"a", "mirror"}, mirrored: true},
		{name: "models-exclude-mirror-model", models: []string{"backup-model"}, targetModel: "synthetic-mirror-model"},
		{name: "models-include-mirror-model", models: []string{"backup-model", "synthetic-mirror-model"}, targetModel: "synthetic-mirror-model", mirrored: true},
		{name: "access-group-excludes-mirror-model", groupModels: []string{"backup-model"}, targetModel: "synthetic-mirror-model"},
		{name: "access-group-includes-mirror-model", groupModels: []string{"backup-model", "synthetic-mirror-model"}, targetModel: "synthetic-mirror-model", mirrored: true},
		{name: "no-allow-lists", mirrored: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var witness, mirrored lockedFallbackWitness
			mirror := lockedFallbackUpstream(t, "mirror", &mirrored)
			_, gateway := orgOnlyLockGateway(t, &witness, nil, func(cfg *config.Config) {
				var metadata map[string]string
				if tc.groupModels != nil {
					cfg.Routing.AccessGroups = config.AccessGroupsConfig{
						"synthetic-mirror-scope-group": {Models: tc.groupModels},
					}
					metadata = map[string]string{"access_groups": "synthetic-mirror-scope-group"}
				}
				cfg.Auth.Keys = append(cfg.Auth.Keys, config.AuthKeyConfig{
					Name: "synthetic-internal-scoped", Key: mirrorScopeKey, KeyType: "internal",
					Providers: tc.providers, Models: tc.models, Metadata: metadata,
				})
				aCfg := cfg.Providers["a"]
				aCfg.Models = append(aCfg.Models, "backup-model")
				cfg.Providers["a"] = aCfg
				cfg.Providers["mirror"] = config.ProviderConfig{BaseURL: mirror.URL, APIFormat: "openai", APIKey: "synthetic-operator-mirror", Models: []string{"synthetic-mirror-model"}}
				cfg.Routing.Mirror = config.MirrorConfig{Enabled: true, Rules: []config.MirrorRule{{SourceModel: "*", TargetProvider: "mirror", TargetModel: tc.targetModel, SampleRate: 1}}}
			})
			lock := http.Header{"X-Agentcc-Provider-Lock": {"a"}}
			status, body, _ := adaptiveHTTPResponse(t, gateway, "backup-model", mirrorScopeKey, false, lock)
			if status != http.StatusOK || !strings.Contains(body, "synthetic locked backup") {
				t.Fatalf("request not served: status=%d body=%s", status, body)
			}
			if !tc.mirrored {
				if status, body, _ := adaptiveHTTPResponse(t, gateway, "backup-model", lockedFallbackInternalKey, false, lock); status != http.StatusOK {
					t.Fatalf("internal key control: status=%d body=%s", status, body)
				}
			}
			// Mirroring is asynchronous: wait for the first mirrored request,
			// then give any further one time to arrive.
			deadline := time.Now().Add(5 * time.Second)
			for len(mirrored.snapshot()) == 0 && time.Now().Before(deadline) {
				time.Sleep(10 * time.Millisecond)
			}
			time.Sleep(300 * time.Millisecond)
			if got := mirrored.snapshot(); len(got) != 1 || !strings.HasPrefix(got[0], "mirror:") {
				t.Fatalf("mirrored requests=%q, want exactly one", got)
			}
		})
	}
}

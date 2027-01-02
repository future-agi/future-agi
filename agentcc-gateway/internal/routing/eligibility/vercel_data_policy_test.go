package eligibility

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestVercelDataPolicyMatrix(t *testing.T) {
	makeEntry := func(id string, mode modeldb.ModelMode, dc string) *catalog.Model {
		return &catalog.Model{
			ID:     id,
			Mode:   mode,
			Prices: catalog.Prices{Prompt: 1e-6, Completion: 2e-6},
			Endpoints: []catalog.Endpoint{{
				ID:               catalog.EndpointID(catalog.SourceVercel, catalog.SourceVercel, id),
				Provider:         "vercel",
				Source:           catalog.SourceVercel,
				UpstreamProvider: catalog.SourceVercel,
				Tag:              catalog.SourceVercel,
				Prices:           catalog.Prices{Prompt: 1e-6, Completion: 2e-6},
				DataCollection:   dc,
			}},
		}
	}
	defaultOrg := &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}}
	allowOrg := &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowDataCollection: true}}
	zdrOrg := &tenant.OrgConfig{
		ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowDataCollection: true},
		Routing:       &tenant.RoutingConfig{DataPolicy: &tenant.DataPolicyConfig{ZDR: true}},
	}
	tightenOrg := &tenant.OrgConfig{
		ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowDataCollection: true},
		Routing:       &tenant.RoutingConfig{DataPolicy: &tenant.DataPolicyConfig{DataCollection: "deny"}},
	}
	regionOrg := &tenant.OrgConfig{
		ManagedModels: &tenant.ManagedModelsConfig{Enabled: true},
		Routing:       &tenant.RoutingConfig{DataPolicy: &tenant.DataPolicyConfig{AllowedRegions: []string{"eu"}}},
	}

	cases := []struct {
		name     string
		org      *tenant.OrgConfig
		prefs    *models.ProviderPrefs
		entry    *catalog.Model
		wantCode string
	}{
		{
			name:  "chat with no-training passes default managed deny",
			org:   defaultOrg,
			entry: makeEntry("alibaba/qwen-3-32b", modeldb.ModeChat, catalog.DataCollectionDeny),
		},
		{
			name:  "empty-mode chat with no-training passes default managed deny",
			org:   defaultOrg,
			entry: makeEntry("openai/gpt-4o", "", catalog.DataCollectionDeny),
		},
		{
			name:     "chat with no_training=none refused under default deny",
			org:      defaultOrg,
			entry:    makeEntry("callstack/apex", modeldb.ModeChat, catalog.DataCollectionAllow),
			wantCode: CodeDataPolicyCollection,
		},
		{
			name:     "chat with unknown policy refused under default deny",
			org:      defaultOrg,
			entry:    makeEntry("vendor/unknown", modeldb.ModeChat, catalog.DataCollectionUnknown),
			wantCode: CodeDataPolicyCollection,
		},
		{
			name:     "evaluation model refused even if endpoint claims deny (defense in depth)",
			org:      defaultOrg,
			entry:    makeEntry("typesafe-ai/jev", modeldb.ModelMode("evaluation"), catalog.DataCollectionDeny),
			wantCode: CodeDataPolicyCollection,
		},
		{
			name:     "non-chat image model refused even if endpoint claims deny (defense in depth)",
			org:      defaultOrg,
			entry:    makeEntry("vendor/img", modeldb.ModeImageGeneration, catalog.DataCollectionDeny),
			wantCode: CodeDataPolicyCollection,
		},
		{
			name:     "strict org ZDR stays fail-closed on chat no-training endpoint",
			org:      zdrOrg,
			entry:    makeEntry("openai/gpt-4o", modeldb.ModeChat, catalog.DataCollectionDeny),
			wantCode: CodeDataPolicyZDR,
		},
		{
			name:     "per-request ZDR stays fail-closed on chat no-training endpoint",
			org:      defaultOrg,
			prefs:    &models.ProviderPrefs{ZDR: ptr(true)},
			entry:    makeEntry("openai/gpt-4o", modeldb.ModeChat, catalog.DataCollectionDeny),
			wantCode: CodeDataPolicyZDR,
		},
		{
			name:  "opt-in allow_data_collection permits no_training=none model",
			org:   allowOrg,
			entry: makeEntry("callstack/apex", modeldb.ModeChat, catalog.DataCollectionAllow),
		},
		{
			name:     "org routing data_policy deny tightens opt-in allow_data_collection",
			org:      tightenOrg,
			entry:    makeEntry("callstack/apex", modeldb.ModeChat, catalog.DataCollectionAllow),
			wantCode: CodeDataPolicyCollection,
		},
		{
			name:  "org routing data_policy deny still allows no-training chat model",
			org:   tightenOrg,
			entry: makeEntry("zai/glm-5", modeldb.ModeChat, catalog.DataCollectionDeny),
		},
		{
			name:     "allowed_regions still fails closed",
			org:      regionOrg,
			entry:    makeEntry("openai/gpt-4o", modeldb.ModeChat, catalog.DataCollectionDeny),
			wantCode: CodeRegionNotAllowed,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			in := &Input{
				Model:      tc.entry.ID,
				ProviderID: "vercel",
				Org:        tc.org,
				Managed:    true,
				Entry:      tc.entry,
				Prefs:      tc.prefs,
			}
			v := Check(in)
			if tc.wantCode == "" {
				if !v.OK {
					t.Fatalf("Check(%s) refused: code=%s reason=%s", tc.entry.ID, v.Code, v.Reason)
				}
			} else if v.OK || v.Code != tc.wantCode {
				t.Fatalf("Check(%s) = OK:%v code:%q reason:%q, want code %q", tc.entry.ID, v.OK, v.Code, v.Reason, tc.wantCode)
			}
		})
	}
}

func TestVercelUnpinnedNativePassThroughFailsClosed(t *testing.T) {
	entry := &catalog.Model{
		ID:   "openai/gpt-4o",
		Mode: modeldb.ModeChat,
		Endpoints: []catalog.Endpoint{{
			Name:           "vercel",
			Source:         catalog.SourceVercel,
			DataCollection: catalog.DataCollectionDeny,
		}},
	}
	org := &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}}
	v := Check(&Input{
		Model:                     "openai/gpt-4o",
		ProviderID:                "vercel",
		Org:                       org,
		Managed:                   true,
		UnpinnedNativePassThrough: true,
		Entry:                     entry,
	})
	if v.OK || v.Code != CodeDataPolicyCollection {
		t.Fatalf("UnpinnedNativePassThrough verdict = %+v, want %s", v, CodeDataPolicyCollection)
	}
}

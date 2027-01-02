package sources

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
)

func TestParseVercelMapsInputOutputCacheLines(t *testing.T) {
	body := []byte(`{
		"object": "list",
		"data": [{
			"id": "anthropic/claude-sonnet-4.5",
			"name": "Claude Sonnet 4.5",
			"description": "Balanced model",
			"created": 1755815280,
			"context_window": 200000,
			"max_tokens": 64000,
			"modalities": {"input": ["text", "image"], "output": ["text"]},
			"supported_parameters": ["max_tokens", "tools"],
			"pricing": {
				"input": "0.000003",
				"output": "0.000015",
				"input_cache_read": "0.0000003",
				"input_cache_write": "0.00000375",
				"image": "0.0048",
				"web_search": "0.005"
			}
		}]
	}`)
	models, err := ParseVercel(body)
	if err != nil {
		t.Fatalf("ParseVercel: %v", err)
	}
	m, ok := models["anthropic/claude-sonnet-4.5"]
	if !ok {
		t.Fatal("missing parsed model")
	}
	if m.Unpriced || !m.Priced() || !m.Sellable() {
		t.Fatalf("model priced/sellable = (%v, %v), unpriced=%v, want priced and sellable", m.Priced(), m.Sellable(), m.Unpriced)
	}
	want := catalog.Prices{
		Prompt:     3e-6,
		Completion: 15e-6,
		CacheRead:  0.3e-6,
		CacheWrite: 3.75e-6,
		Image:      0.0048,
		WebSearch:  0.005,
	}
	if m.Prices != want {
		t.Errorf("Prices = %+v, want %+v", m.Prices, want)
	}
	if m.InputPerToken != want.Prompt || m.OutputPerToken != want.Completion || m.CacheReadPerToken != want.CacheRead {
		t.Errorf("mirrored per-token fields = (%v, %v, %v), want (%v, %v, %v)",
			m.InputPerToken, m.OutputPerToken, m.CacheReadPerToken, want.Prompt, want.Completion, want.CacheRead)
	}
	if m.ContextLength != 200000 || m.MaxOutputTokens != 64000 {
		t.Errorf("limits = (%d, %d), want (200000, 64000)", m.ContextLength, m.MaxOutputTokens)
	}
	if len(m.Endpoints) != 1 || m.Endpoints[0].Source != catalog.SourceVercel || m.Endpoints[0].UpstreamProvider != catalog.SourceVercel {
		t.Errorf("endpoints = %+v, want single vercel endpoint", m.Endpoints)
	}
}

func TestParseVercelTypeBecomesMode(t *testing.T) {
	for typ, want := range map[string]modeldb.ModelMode{
		"language": "chat", "embedding": "embedding", "image": "image_generation", "video": "video",
		"audio": "audio_speech", "speech": "audio_speech", "transcription": "audio_transcription", "reranking": "rerank",
		"realtime": "realtime", "evaluation": "evaluation", "extraction": "extraction", " Language ": "chat", "": "",
	} {
		for name, pricing := range map[string]string{"priced": `{"input":"0.000001","output":"0.000002"}`, "unpriced": `{}`} {
			models, err := ParseVercel([]byte(fmt.Sprintf(`{"data":[{"id":"a/m","type":%q,"pricing":%s}]}`, typ, pricing)))
			if err != nil {
				t.Fatal(err)
			}
			m := models["a/m"]
			if m.Mode != want || m.Unpriced != (name == "unpriced") {
				t.Errorf("type %q, %s: mode %q (unpriced %v), want %q", typ, name, m.Mode, m.Unpriced, want)
			}
			if info := m.ModelInfo("vercel/a/m", "vercel"); want != "" && info.Mode != want {
				t.Errorf("type %q, %s: listed as %q, want %q", typ, name, info.Mode, want)
			}
		}
	}

	// Without a type the modalities decide, as before.
	models, err := ParseVercel([]byte(`{"data":[{"id":"a/draws","modalities":{"input":["text"],"output":["image"]}},{"id":"a/chat"}]}`))
	if err != nil {
		t.Fatal(err)
	}
	for id, want := range map[string]modeldb.ModelMode{"a/draws": modeldb.ModeImageGeneration, "a/chat": modeldb.ModeChat} {
		if got := models[id].ModelInfo(id, "vercel").Mode; got != want {
			t.Errorf("%s without a type is listed as %q, want %q", id, got, want)
		}
	}
}

// Every model of the bundled list states its kind.
func TestBundledVercelModelsHaveAMode(t *testing.T) {
	models, _, err := BundledVercel()
	if err != nil {
		t.Fatal(err)
	}
	modes := map[modeldb.ModelMode]int{}
	for id, m := range models {
		if m.Mode == "" {
			t.Errorf("%s has no mode", id)
		}
		modes[m.Mode]++
	}
	for _, mode := range []modeldb.ModelMode{"chat", "embedding", "video", "evaluation"} {
		if modes[mode] == 0 {
			t.Errorf("no model of mode %q in %v", mode, modes)
		}
	}
}

func TestParseVercelTiersBecomePromptThresholds(t *testing.T) {
	body := []byte(`{
		"object": "list",
		"data": [{
			"id": "anthropic/claude-sonnet-4.5",
			"context_window": 1000000,
			"modalities": {"input": ["text"], "output": ["text"]},
			"pricing": {
				"input": "0.000003",
				"output": "0.000015",
				"input_cache_read": "0.0000003",
				"input_cache_write": "0.00000375",
				"input_tiers": [
					{"cost": "0.000003", "min": 0, "max": 200001},
					{"cost": "0.000006", "min": 200001}
				],
				"output_tiers": [
					{"cost": "0.000015", "min": 0, "max": 200001},
					{"cost": "0.0000225", "min": 200001}
				],
				"input_cache_read_tiers": [
					{"cost": "0.0000003", "min": 0, "max": 200001},
					{"cost": "0.0000006", "min": 200001}
				],
				"input_cache_write_tiers": [
					{"cost": "0.00000375", "min": 0, "max": 200001},
					{"cost": "0.0000075", "min": 200001}
				]
			}
		}]
	}`)
	models, err := ParseVercel(body)
	if err != nil {
		t.Fatalf("ParseVercel: %v", err)
	}
	m := models["anthropic/claude-sonnet-4.5"]
	if m == nil || m.Unpriced || !m.Priced() {
		t.Fatalf("tiered model = %+v, want priced", m)
	}
	if len(m.PriceTiers) != 1 {
		t.Fatalf("len(PriceTiers) = %d, want 1 (%+v)", len(m.PriceTiers), m.PriceTiers)
	}
	tier := m.PriceTiers[0]
	if tier.MinPromptTokens != 200001 {
		t.Errorf("MinPromptTokens = %d, want 200001", tier.MinPromptTokens)
	}
	if tier.Prices.Prompt != 6e-6 || tier.Prices.Completion != 22.5e-6 ||
		tier.Prices.CacheRead != 0.6e-6 || tier.Prices.CacheWrite != 7.5e-6 {
		t.Errorf("tier.Prices = %+v, want prompt=6e-6 completion=22.5e-6 cache_read=0.6e-6 cache_write=7.5e-6", tier.Prices)
	}
	card := m.Prices.Card(m.PriceTiers)
	if at, above := card.At(200000, time.Now()), card.At(200001, time.Now()); at.Prompt != 3e-6 || above.Prompt != 6e-6 {
		t.Errorf("prompt price at 200000 tokens = %v and at 200001 = %v, want 3e-6 and 6e-6", at.Prompt, above.Prompt)
	}
	if len(m.Endpoints) != 1 || len(m.Endpoints[0].PriceTiers) != 1 || m.Endpoints[0].PriceTiers[0].MinPromptTokens != 200001 {
		t.Errorf("endpoint tiers = %+v", m.Endpoints)
	}
}

func TestParseVercelUnpairedTiersListUnpriced(t *testing.T) {
	body := []byte(`{
		"object": "list",
		"data": [
			{
				"id": "acme/missing-output-tiers",
				"pricing": {
					"input": "0.000005",
					"output": "0.00002",
					"input_tiers": [
						{"cost": "0.000005", "min": 0, "max": 200000},
						{"cost": "0.00001", "min": 200000}
					]
				}
			},
			{
				"id": "acme/mismatched-min",
				"pricing": {
					"input": "0.000005",
					"output": "0.00002",
					"input_tiers": [
						{"cost": "0.000005", "min": 0, "max": 200000},
						{"cost": "0.00001", "min": 200000}
					],
					"output_tiers": [
						{"cost": "0.00002", "min": 0, "max": 256000},
						{"cost": "0.00004", "min": 256000}
					]
				}
			},
			{
				"id": "acme/good-flat",
				"pricing": {"input": "0.000001", "output": "0.000002"}
			}
		]
	}`)
	models, err := ParseVercel(body)
	if err != nil {
		t.Fatalf("ParseVercel: %v", err)
	}
	for _, id := range []string{"acme/missing-output-tiers", "acme/mismatched-min"} {
		m := models[id]
		if m == nil {
			t.Fatalf("expected %s to remain listed as unpriced", id)
		}
		if !m.Unpriced || m.Priced() || m.Sellable() || len(m.PriceTiers) != 0 || len(m.Endpoints) != 0 {
			t.Errorf("%s: got unpriced=%v priced=%v sellable=%v tiers=%d endpoints=%d, want unpriced with no tiers/endpoints",
				id, m.Unpriced, m.Priced(), m.Sellable(), len(m.PriceTiers), len(m.Endpoints))
		}
	}
	if good := models["acme/good-flat"]; good == nil || !good.Priced() || !good.Sellable() {
		t.Errorf("good-flat = %+v, want priced and sellable", good)
	}
}

func TestParseVercelMissingPricingNotSellable(t *testing.T) {
	body := []byte(`{
		"object": "list",
		"data": [
			{"id": "acme/no-pricing"},
			{"id": "acme/empty-pricing", "pricing": {}},
			{"id": "acme/only-input", "pricing": {"input": "0.000001"}},
			{"id": "acme/zero-prices", "pricing": {"input": "0", "output": "0"}},
			{"id": "acme/negative-price", "pricing": {"input": "-0.000001", "output": "0.000002"}},
			{"id": "acme/valid", "pricing": {"input": "0.000001", "output": "0.000002"}}
		]
	}`)
	models, err := ParseVercel(body)
	if err != nil {
		t.Fatalf("ParseVercel: %v", err)
	}
	for _, id := range []string{"acme/no-pricing", "acme/empty-pricing", "acme/only-input", "acme/zero-prices", "acme/negative-price"} {
		m := models[id]
		if m == nil {
			t.Fatalf("expected %s to be listed", id)
		}
		if !m.Unpriced || m.Sellable() || m.ManagedBillable(catalog.SourceVercel) {
			t.Errorf("%s: unpriced=%v sellable=%v billable=%v, want unpriced and unsellable",
				id, m.Unpriced, m.Sellable(), m.ManagedBillable(catalog.SourceVercel))
		}
	}
	if valid := models["acme/valid"]; valid == nil || !valid.Sellable() || !valid.ManagedBillable(catalog.SourceVercel) {
		t.Errorf("acme/valid = %+v, want sellable and managed-billable", valid)
	}
}

func TestVercelSnapshotSeedsStoreAtBoot(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Providers = map[string]config.ProviderConfig{
		"vercel": {
			Type:          "vercel",
			Managed:       true,
			CatalogSource: catalog.SourceVercel,
		},
	}
	in := []catalog.Source{{ProviderID: "vercel", Type: "vercel", URL: "https://ai-gateway.vercel.sh/v1/models"}}
	resolved, err := Resolve(cfg, in)
	if err != nil {
		t.Fatalf("Resolve: %v", err)
	}
	if len(resolved) != 1 || resolved[0].Kind() != catalog.SourceVercel || resolved[0].Parse == nil || resolved[0].Bundled == nil {
		t.Fatalf("resolved = %+v, want Parse and Bundled attached for vercel", resolved)
	}

	store := catalog.NewStore()
	if err := store.Configure(catalog.OptionsFromConfig(cfg, resolved)); err != nil {
		t.Fatalf("Configure: %v", err)
	}
	catalog.SeedStatic(store, resolved)

	snaps := store.Load().Snapshots()
	if len(snaps) != 1 {
		t.Fatalf("snapshots = %d, want 1", len(snaps))
	}
	snap := snaps[0]
	if snap.ProviderID != "vercel" || snap.Source != catalog.OriginBundled || snap.CatalogSource != catalog.SourceVercel {
		t.Fatalf("seeded snapshot = %+v", snap)
	}
	if snap.FetchedAt.IsZero() {
		t.Error("bundled vercel snapshot has zero fetched_at")
	}
	if snap.UpstreamFeeBps != 0 {
		t.Errorf("UpstreamFeeBps = %d, want 0", snap.UpstreamFeeBps)
	}
	if len(snap.Models) == 0 {
		t.Fatal("bundled vercel snapshot seeded 0 models")
	}
	if len(store.History(0)) != 0 {
		t.Errorf("seed created %d history entries, want 0", len(store.History(0)))
	}
	// At least one known flat-priced language model is seeded and billable.
	m, ok := store.Load().Get("vercel", "openai/gpt-4o")
	if !ok || !m.Priced() || !m.ManagedBillable(catalog.SourceVercel) {
		t.Errorf("seeded openai/gpt-4o = %+v (ok=%v), want priced and managed-billable", m, ok)
	}
}

func TestVercelFetchFailureKeepsPreviousSnapshot(t *testing.T) {
	var fail atomic.Bool
	var sawAuthHeader atomic.Bool
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "" {
			sawAuthHeader.Store(true)
		}
		if fail.Load() {
			http.Error(w, "upstream down", http.StatusServiceUnavailable)
			return
		}
		w.Write([]byte(`{"object":"list","data":[{"id":"openai/gpt-4o","context_window":128000,"modalities":{"input":["text"],"output":["text"]},"pricing":{"input":"0.0000025","output":"0.00001"}}]}`))
	}))
	t.Cleanup(up.Close)

	cfg := config.DefaultConfig()
	cfg.Providers = map[string]config.ProviderConfig{
		"vercel": {
			Type:          "vercel",
			BaseURL:       up.URL,
			APIFormat:     "openai",
			APIKey:        "synthetic-never-sent-to-models",
			Managed:       true,
			CatalogSource: catalog.SourceVercel,
		},
	}
	resolved, err := Resolve(cfg, []catalog.Source{{ProviderID: "vercel", Type: "vercel", URL: up.URL + "/v1/models"}})
	if err != nil {
		t.Fatalf("Resolve: %v", err)
	}
	store := catalog.NewStore()
	if err := store.Configure(catalog.OptionsFromConfig(cfg, resolved)); err != nil {
		t.Fatalf("Configure: %v", err)
	}
	catalog.SeedStatic(store, resolved)

	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	r := catalog.NewRefresher(ctx, store, resolved, nil)

	// First live fetch succeeds without sending any Authorization header.
	r.RefreshModels("vercel")
	if sawAuthHeader.Load() {
		t.Fatal("/v1/models fetch sent an Authorization header; Vercel model list must be fetched without key")
	}
	beforeID := store.Load().ID()
	m, ok := store.Load().Get("vercel", "openai/gpt-4o")
	if !ok || m.Prices.Prompt != 2.5e-6 || m.Prices.Completion != 10e-6 {
		t.Fatalf("after live refresh openai/gpt-4o = %+v (ok=%v)", m, ok)
	}

	// Subsequent fetch failure preserves the previous snapshot untouched.
	fail.Store(true)
	r.RefreshModels("vercel")
	if got := store.Load().ID(); got != beforeID {
		t.Fatalf("snapshot ID changed on failed fetch: got %s, want %s", got, beforeID)
	}
	if _, ok := store.Load().Get("vercel", "openai/gpt-4o"); !ok {
		t.Fatal("failed fetch dropped previously known model")
	}
}

func TestParseVercelNoTrainingMapping(t *testing.T) {
	body := []byte(`{
		"object": "list",
		"data": [
			{"id":"vendor/chat-all","type":"language","zdr":"all","no_training":"all","pricing":{"input":"0.000001","output":"0.000002"}},
			{"id":"vendor/chat-some","type":"language","zdr":"some","no_training":"some","pricing":{"input":"0.000001","output":"0.000002"}},
			{"id":"vendor/chat-none","type":"language","zdr":"none","no_training":"none","pricing":{"input":"0.000001","output":"0.000002"}},
			{"id":"vendor/chat-unknown","type":"language","pricing":{"input":"0.000001","output":"0.000002"}},
			{"id":"vendor/chat-empty-type","no_training":"all","pricing":{"input":"0.000001","output":"0.000002"}},
			{"id":"typesafe-ai/jev","type":"evaluation","zdr":"all","no_training":"all","pricing":{"input":"0.000000042","output":"0"}},
			{"id":"vendor/image-all","type":"image","zdr":"all","no_training":"all","pricing":{"input":"0.000001","output":"0.000002"}},
			{"id":"vendor/speech-none","type":"speech","zdr":"none","no_training":"none","pricing":{"input":"0.000001","output":"0.000002"}}
		]
	}`)
	models, err := ParseVercel(body)
	if err != nil {
		t.Fatalf("ParseVercel: %v", err)
	}
	cases := map[string]string{
		"vendor/chat-all":        catalog.DataCollectionDeny,
		"vendor/chat-some":       catalog.DataCollectionDeny,
		"vendor/chat-none":       catalog.DataCollectionAllow,
		"vendor/chat-unknown":    catalog.DataCollectionUnknown,
		"vendor/chat-empty-type": catalog.DataCollectionDeny,
		"typesafe-ai/jev":        catalog.DataCollectionUnknown,
		"vendor/image-all":       catalog.DataCollectionUnknown,
		"vendor/speech-none":     catalog.DataCollectionAllow,
	}
	for id, wantDC := range cases {
		m := models[id]
		if m == nil || len(m.Endpoints) != 1 {
			t.Fatalf("%s: unexpected model/endpoints: %+v", id, m)
		}
		ep := m.Endpoints[0]
		if ep.DataCollection != wantDC {
			t.Errorf("%s: DataCollection = %q, want %q", id, ep.DataCollection, wantDC)
		}
		if ep.ZDR != nil {
			t.Errorf("%s: ZDR = %v, want nil (strict ZDR stays fail-closed)", id, *ep.ZDR)
		}
	}
}

func TestBundledVercelNoTrainingClassification(t *testing.T) {
	models, _, err := BundledVercel()
	if err != nil {
		t.Fatalf("BundledVercel: %v", err)
	}
	for id, m := range models {
		for _, ep := range m.Endpoints {
			if ep.ZDR != nil {
				t.Fatalf("%s: bundled endpoint set ZDR=%v, want nil (strict ZDR stays fail-closed)", id, *ep.ZDR)
			}
		}
	}
	for _, id := range []string{"openai/gpt-4o", "alibaba/qwen-3-32b", "zai/glm-5"} {
		m := models[id]
		if m == nil || len(m.Endpoints) != 1 || m.Endpoints[0].DataCollection != catalog.DataCollectionDeny {
			t.Errorf("%s: got %+v, want DataCollection=%q", id, m, catalog.DataCollectionDeny)
		}
	}
	if m := models["callstack/apex"]; m == nil || len(m.Endpoints) != 1 || m.Endpoints[0].DataCollection != catalog.DataCollectionAllow {
		t.Errorf("callstack/apex: got %+v, want DataCollection=%q", m, catalog.DataCollectionAllow)
	}
	if m := models["typesafe-ai/jev"]; m == nil || len(m.Endpoints) != 1 || m.Endpoints[0].DataCollection != catalog.DataCollectionUnknown {
		t.Errorf("typesafe-ai/jev: got %+v, want DataCollection=%q (evaluation stays fail-closed)", m, catalog.DataCollectionUnknown)
	}
}

func TestParseAndApplyVercelEndpoints(t *testing.T) {
	models, err := ParseVercel([]byte(`{
		"object": "list",
		"data": [
			{"id":"vendor/downgrade","type":"language","no_training":"all","pricing":{"input":"0.000001","output":"0.000002"}},
			{"id":"vendor/upgrade-chat","type":"language","pricing":{"input":"0.000001","output":"0.000002"}},
			{"id":"vendor/keep-none","type":"language","no_training":"none","pricing":{"input":"0.000001","output":"0.000002"}},
			{"id":"vendor/eval-keep-closed","type":"evaluation","pricing":{"input":"0.000001","output":"0.000002"}}
		]
	}`))
	if err != nil {
		t.Fatalf("ParseVercel: %v", err)
	}
	eps, err := ParseVercelEndpoints([]byte(`{
		"data": [
			{"model_id":"vendor/downgrade","provider":"p1","has_no_training":false,"has_zdr":false},
			{"model_id":"vendor/upgrade-chat","provider":"p1","has_no_training":true,"has_zdr":true},
			{"model_id":"vendor/upgrade-chat","provider":"p2","has_no_training":false,"has_zdr":false},
			{"model_id":"vendor/keep-none","provider":"p1","has_no_training":true,"has_zdr":true},
			{"model_id":"vendor/eval-keep-closed","provider":"p1","has_no_training":true,"has_zdr":true}
		]
	}`))
	if err != nil {
		t.Fatalf("ParseVercelEndpoints: %v", err)
	}
	if len(eps) != 5 {
		t.Fatalf("len(eps) = %d, want 5", len(eps))
	}
	ApplyVercelEndpoints(models, eps)

	want := map[string]string{
		"vendor/downgrade":        catalog.DataCollectionAllow,
		"vendor/upgrade-chat":     catalog.DataCollectionDeny,
		"vendor/keep-none":        catalog.DataCollectionAllow,
		"vendor/eval-keep-closed": catalog.DataCollectionUnknown,
	}
	for id, wantDC := range want {
		ep := models[id].Endpoints[0]
		if ep.DataCollection != wantDC {
			t.Errorf("%s: DataCollection = %q, want %q", id, ep.DataCollection, wantDC)
		}
		if ep.ZDR != nil {
			t.Errorf("%s: ZDR = %v, want nil", id, *ep.ZDR)
		}
	}
}

func TestParseVercelSkipsMetaRouterModels(t *testing.T) {
	body := []byte(`{"data":[
		{"id":"vercel/auto","type":"language","no_training":"all","pricing":{"input":"0.000001","output":"0.000002"}},
		{"id":"Vercel/Router","type":"language","no_training":"all","pricing":{"input":"0.000001","output":"0.000002"}},
		{"id":" vercel/fast ","type":"language","no_training":"all","pricing":{"input":"0.000001","output":"0.000002"}},
		{"id":"openai/gpt-4o","type":"language","no_training":"all","pricing":{"input":"0.0000025","output":"0.00001"}}
	]}`)
	got, err := ParseVercel(body)
	if err != nil {
		t.Fatalf("ParseVercel: %v", err)
	}
	for _, meta := range []string{"vercel/auto", "Vercel/Router", " vercel/fast "} {
		if _, ok := got[meta]; ok {
			t.Errorf("ParseVercel ingested meta-router %q; must skip vercel/* on live refresh", meta)
		}
	}
	if _, ok := got["openai/gpt-4o"]; !ok {
		t.Fatal("ParseVercel dropped valid model openai/gpt-4o")
	}
}

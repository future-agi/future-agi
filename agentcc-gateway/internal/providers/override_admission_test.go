package providers

import (
	"bytes"
	"context"
	"log/slog"
	"reflect"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/admission"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestOrgProviderAdmissionDoesNotRegisterLimiters(t *testing.T) {
	cache := NewOrgProviderCache(map[string]config.ProviderConfig{
		"own": {APIFormat: "openai", BaseURL: "https://upstream.invalid", SkipTLS: true, MaxConcurrent: 7},
	}, false)
	t.Cleanup(cache.EvictAll)
	pc := &tenant.ProviderConfig{Enabled: true, APIKey: "synthetic", Models: []string{"vendor/allowed"}}
	var logs bytes.Buffer
	logger := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
	t.Cleanup(func() { slog.SetDefault(logger) })

	before := admission.Snapshot()
	for i := 0; i < 3; i++ {
		p, err := cache.GetOrCreateWithTenantConfig("probe-org", "own", pc.APIKey, pc, true)
		if err != nil {
			t.Fatal(err)
		}
		if p == nil || !IsOrgInstance(p, "probe-org") {
			t.Fatalf("lost org provider identity: %v", p)
		}
		if cache.Count() != 0 {
			t.Fatal("probe populated the provider cache")
		}
		// Snapshot includes both the live limiter gauges AND retained metric
		// entries. Creating then closing a limiter is still a mutation.
		if after := admission.Snapshot(); !reflect.DeepEqual(before, after) {
			t.Fatalf("ELIG-005: admission registry changed: before=%+v after=%+v", before, after)
		}
	}
	if logs.Len() != 0 {
		t.Fatalf("ELIG-005: cold inspection logged %d bytes", logs.Len())
	}

	live, err := cache.GetOrCreateWithTenantConfig("probe-org", "own", pc.APIKey, pc)
	if err != nil {
		t.Fatal(err)
	}
	before = admission.Snapshot()
	logs.Reset()
	for i := 0; i < 3; i++ {
		p, err := cache.GetOrCreateWithTenantConfig("probe-org", "own", pc.APIKey, pc, true)
		if err != nil || p != live || cache.Count() != 1 {
			t.Fatalf("warm probe must reuse cached instance: p=%v err=%v count=%d", p, err, cache.Count())
		}
	}
	if after := admission.Snapshot(); !reflect.DeepEqual(before, after) || logs.Len() != 0 {
		t.Fatal("warm probe changed the limiter registry or emitted logs")
	}
}

func TestColdAdmissionProviderCannotExecute(t *testing.T) {
	cache := NewOrgProviderCache(map[string]config.ProviderConfig{
		"own": {APIFormat: "openai", Type: "openrouter", BaseURL: "https://upstream.invalid"},
	}, false)
	p, err := cache.GetOrCreateWithTenantConfig("probe-org", "own", "synthetic", nil, true)
	if err != nil {
		t.Fatal(err)
	}
	if wire, ok := p.(interface{ UsesOpenRouter() bool }); !ok || !wire.UsesOpenRouter() {
		t.Fatal("inspection lost the inherited wire-format classification")
	}
	if _, err := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{}); err == nil {
		t.Fatal("inspection provider must refuse execution")
	}
	chunks, errs := p.StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{})
	if _, open := <-chunks; open {
		t.Fatal("inspection provider produced a chunk")
	}
	if err, open := <-errs; !open || err == nil {
		t.Fatal("inspection provider did not refuse streaming execution")
	}
	if _, open := <-errs; open {
		t.Fatal("inspection error channel did not close")
	}
	if _, err := p.ListModels(context.Background()); err == nil {
		t.Fatal("inspection provider must not perform discovery")
	}
	if err := p.Close(); err != nil {
		t.Fatal(err)
	}
}

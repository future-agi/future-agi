package providers

import (
	"context"
	"encoding/json"
	"net"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// twelvelabsVideoRequest is a Pegasus request with a video in it, so the
// provider gets as far as connecting instead of refusing the request itself.
func twelvelabsVideoRequest() *models.ChatCompletionRequest {
	return &models.ChatCompletionRequest{
		Model: "pegasus1.5",
		Messages: []models.Message{{
			Role:    "user",
			Content: json.RawMessage(`[{"type":"text","text":"Describe."},{"type":"video_url","video_url":{"url":"https://e.com/v.mp4"}}]`),
		}},
	}
}

func twelvelabsOrgProvider(t *testing.T, port string) Provider {
	t.Helper()
	p, err := NewOrgProviderCache(nil, false).GetOrCreateWithTenantConfig("org-1", "twelvelabs-custom", "org-key", &tenant.ProviderConfig{
		APIKey:    "org-key",
		BaseURL:   "http://localhost:" + port,
		APIFormat: "twelvelabs",
		Enabled:   true,
	})
	if err != nil {
		t.Fatalf("GetOrCreateWithTenantConfig: %v", err)
	}
	return p
}

// Organization TwelveLabs transports use the gateway's configured dialer.
func TestGetOrCreate_TwelveLabsDialRefusesAHostThatNoLongerResolvesPublic(t *testing.T) {
	orgUpstream, orgHits, _ := recordingUpstream(t)
	_, port, _ := net.SplitHostPort(strings.TrimPrefix(orgUpstream.URL, "http://"))
	stubLookupIP(t, map[string][]string{"localhost": {"203.0.113.7"}})

	p := twelvelabsOrgProvider(t, port)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	_, err := p.ChatCompletion(ctx, twelvelabsVideoRequest())
	if err == nil {
		t.Fatal("ChatCompletion succeeded against a loopback upstream")
	}
	if msg := err.Error(); strings.Contains(msg, "127.0.0.1") || strings.Contains(msg, "::1") {
		t.Errorf("error %q names the address the host resolved to", msg)
	}
	if got := orgHits.Load(); got != 0 {
		t.Errorf("loopback upstream received %d request(s) carrying the org's key", got)
	}
}

// The control for the test above: with the dial check out of the way, the
// same request does reach the upstream, so the refusal above comes from the
// dialer and not from the request itself.
func TestGetOrCreate_TwelveLabsReachesItsUpstreamWhenTheDialIsAllowed(t *testing.T) {
	orgUpstream, orgHits, _ := recordingUpstream(t)
	_, port, _ := net.SplitHostPort(strings.TrimPrefix(orgUpstream.URL, "http://"))
	stubLookupIP(t, map[string][]string{"localhost": {"203.0.113.7"}})
	allowLoopbackDial(t)

	p := twelvelabsOrgProvider(t, port)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	_, _ = p.ChatCompletion(ctx, twelvelabsVideoRequest())
	if got := orgHits.Load(); got == 0 {
		t.Error("the upstream received no request although the dial was allowed")
	}
}

// Cold policy inspection of an organization's TwelveLabs provider describes
// it without building it, as for the other native formats, instead of
// refusing the format.
func TestOrgProviderAdmission_TwelveLabsIsInspectedWithoutBuilding(t *testing.T) {
	cache := NewOrgProviderCache(nil, false)
	t.Cleanup(cache.EvictAll)
	pc := &tenant.ProviderConfig{
		APIKey:    "org-key",
		BaseURL:   "https://203.0.113.7",
		APIFormat: "twelvelabs",
		Enabled:   true,
	}
	p, err := cache.GetOrCreateWithTenantConfig("org-1", "twelvelabs-custom", pc.APIKey, pc, true)
	if err != nil {
		t.Fatalf("cold inspection of a twelvelabs org provider: %v", err)
	}
	if p == nil || !IsOrgInstance(p, "org-1") {
		t.Fatalf("inspection lost the org provider identity: %v", p)
	}
	if cache.Count() != 0 {
		t.Fatal("inspection populated the provider cache")
	}
	if _, err := p.ChatCompletion(context.Background(), twelvelabsVideoRequest()); err == nil {
		t.Fatal("inspection provider must refuse execution")
	}
}

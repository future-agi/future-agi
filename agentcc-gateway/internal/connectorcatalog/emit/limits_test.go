package emit

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/bundle/canonjson"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

const limitsSource = "https://vendor.example.com/docs/rate-limits"

// limitsCatalog has four rest providers: one with a retry policy and a cited
// vendor rate limit, one with a retry policy only, one with a cited limit
// only, and one with neither.
func limitsCatalog() *manifest.Catalog {
	mk := func(id string) *manifest.Provider {
		return oauthProvider(id, "futureagi-rest", manifest.KindREST, "https://{connectorsHost}/"+id+"/mcp")
	}
	both, retryOnly, limitOnly, none := mk("both"), mk("retryonly"), mk("limitonly"), mk("none")
	retry := &manifest.Retry{On: []int{429, 503}, HonorRetryAfter: true}
	limit := []manifest.RateLimit{{Scope: "user", Requests: 10000, Per: "10m", Source: limitsSource}}
	both.Retry, both.RateLimits = retry, limit
	retryOnly.Retry = &manifest.Retry{On: []int{429}, HonorRetryAfter: false}
	limitOnly.RateLimits = limit
	cat := &manifest.Catalog{}
	for _, p := range []*manifest.Provider{both, retryOnly, limitOnly, none} {
		cat.Apps = append(cat.Apps, appWith(p.App, p))
	}
	return cat
}

func gatewayEntryFor(t *testing.T, cat *manifest.Catalog, app string) canonjson.Object {
	t.Helper()
	for _, e := range list(t, parse(t, emitTarget(t, TargetGateway, cat, testMeta)["gateway-servers.json"]), "servers") {
		if member(e, "app") == app {
			return e
		}
	}
	t.Fatalf("no gateway entry for %s", app)
	return nil
}

func TestGatewayEntryLimits(t *testing.T) {
	cat := limitsCatalog()

	both, ok := member(gatewayEntryFor(t, cat, "both"), "limits").(canonjson.Object)
	if !ok {
		t.Fatal("a provider with retry and rate limit facts emits no limits object")
	}
	retry, _ := member(both, "retry").(canonjson.Object)
	if got := member(retry, "maxAttempts"); got != int64(manifest.RetryMaxAttempts) {
		t.Errorf("maxAttempts = %v (%T), want %d", got, got, manifest.RetryMaxAttempts)
	}
	on, _ := member(retry, "retryOn").([]any)
	if len(on) != 2 || on[0] != int64(429) || on[1] != int64(503) {
		t.Errorf("retryOn = %v", on)
	}
	if member(retry, "honoursRetryAfter") != true {
		t.Errorf("honoursRetryAfter = %v", member(retry, "honoursRetryAfter"))
	}
	// restmcp retries a non-429 status only for an idempotent tool, and
	// returns a Retry-After longer than the cap to the caller.
	if idem, _ := member(retry, "idempotentOnly").([]any); len(idem) != 1 || idem[0] != int64(503) {
		t.Errorf("idempotentOnly = %v, want [503]", member(retry, "idempotentOnly"))
	}
	if got := member(retry, "maxRetryAfterSeconds"); got != int64(manifest.RetryMaxWaitSeconds) {
		t.Errorf("maxRetryAfterSeconds = %v (%T), want %d", got, got, manifest.RetryMaxWaitSeconds)
	}
	vrl, _ := member(both, "vendorRateLimit").(canonjson.Object)
	if member(vrl, "source") != limitsSource {
		t.Errorf("vendorRateLimit.source = %v", member(vrl, "source"))
	}
	text, _ := member(vrl, "text").(string)
	for _, want := range []string{"10000", "10m", "user"} {
		if !strings.Contains(text, want) {
			t.Errorf("vendorRateLimit.text %q lacks %q", text, want)
		}
	}

	ro, ok := member(gatewayEntryFor(t, cat, "retryonly"), "limits").(canonjson.Object)
	if !ok {
		t.Fatal("a retry-only provider emits no limits object")
	}
	if member(ro, "vendorRateLimit") != nil {
		t.Error("a provider with no cited rate limit emits a vendorRateLimit")
	}
	if r, _ := member(ro, "retry").(canonjson.Object); member(r, "honoursRetryAfter") != false {
		t.Error("honoursRetryAfter must be present and false")
	}
	if r, _ := member(ro, "retry").(canonjson.Object); member(r, "idempotentOnly") != nil || member(r, "maxRetryAfterSeconds") != nil {
		t.Errorf("a 429-only policy that ignores Retry-After carries a qualifier: %v", r)
	}

	lo, ok := member(gatewayEntryFor(t, cat, "limitonly"), "limits").(canonjson.Object)
	if !ok {
		t.Fatal("a limit-only provider emits no limits object")
	}
	if member(lo, "retry") != nil || member(lo, "vendorRateLimit") == nil {
		t.Errorf("limit-only limits = %v", lo)
	}

	if member(gatewayEntryFor(t, cat, "none"), "limits") != nil {
		t.Error("a provider with no facts emits a limits object")
	}
}

func TestVendorRateLimitNeedsSource(t *testing.T) {
	cat := limitsCatalog()
	cat.Apps[0].Providers[0].RateLimits[0].Source = ""
	_, err := Target(TargetGateway, cat, testMeta)
	wantError(t, err, "source")
}

func TestVendorRateLimitKeepsEverySource(t *testing.T) {
	cat := limitsCatalog()
	p := cat.Apps[0].Providers[0]
	p.RateLimits = append(p.RateLimits, manifest.RateLimit{Scope: "app", Requests: 5, Per: "1s", Source: "https://vendor.example.com/docs/other"})
	limits, _ := member(gatewayEntryFor(t, cat, "both"), "limits").(canonjson.Object)
	vrl, _ := member(limits, "vendorRateLimit").(canonjson.Object)
	text, _ := member(vrl, "text").(string)
	if !strings.Contains(text, "10000") || !strings.Contains(text, "5 requests per 1s") || !strings.Contains(text, "https://vendor.example.com/docs/other") {
		t.Errorf("a limit with another source was dropped or left uncited: %q", text)
	}
}

func TestDocsRateLimitsLine(t *testing.T) {
	files := emitTarget(t, TargetDocs, limitsCatalog(), testMeta)
	card := func(app string) string { return string(files["docs/apps/"+app+".md"]) }
	const label = "Rate limits and retries"

	both := card("both")
	if !strings.Contains(both, label) {
		t.Fatalf("no %q line:\n%s", label, both)
	}
	for _, want := range []string{"429", "503", "Retry-After", "10000 requests per 10m", "<" + limitsSource + ">"} {
		if !strings.Contains(both, want) {
			t.Errorf("both's card lacks %q:\n%s", want, both)
		}
	}
	for _, want := range []string{"only for an idempotent tool", "503", "longer than 10 seconds"} {
		if !strings.Contains(both, want) {
			t.Errorf("both's card lacks the qualifier %q:\n%s", want, both)
		}
	}
	if c := card("retryonly"); !strings.Contains(c, label) || strings.Contains(c, "Retry-After") {
		t.Errorf("retry-only card:\n%s", c)
	}
	if c := card("retryonly"); strings.Contains(c, "idempotent") || strings.Contains(c, "10 seconds") {
		t.Errorf("retry-only card states a qualifier that does not apply:\n%s", c)
	}
	if !strings.Contains(card("limitonly"), label) {
		t.Error("limit-only card has no line")
	}
	if strings.Contains(card("none"), label) {
		t.Error("a provider with no facts has the line")
	}
}

func TestJoinOr(t *testing.T) {
	for _, tc := range []struct {
		in   []string
		want string
	}{
		{nil, ""},
		{[]string{"503"}, "503"},
		{[]string{"500", "503"}, "500 or 503"},
		{[]string{"500", "502", "503"}, "500, 502 or 503"},
	} {
		if got := joinOr(tc.in); got != tc.want {
			t.Errorf("joinOr(%v) = %q, want %q", tc.in, got, tc.want)
		}
	}
}

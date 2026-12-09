package common

import (
	"net/http"
	"net/http/httptest"
	"net/url"
	"testing"
)

func TestP1_4_ProviderCheckRedirectBlocksSSRFAndStripsCrossOriginCredentials(t *testing.T) {
	check := ProviderCheckRedirect(map[string]string{
		"X-Custom-Provider-Secret": "top-secret",
	})

	mustURL := func(raw string) *url.URL {
		u, err := url.Parse(raw)
		if err != nil {
			t.Fatalf("url.Parse(%q): %v", raw, err)
		}
		return u
	}

	publicOrigin := &http.Request{URL: mustURL("https://api.anthropic.com/v1/messages")}

	// 1. SSRF / Metadata / Private / Loopback / Downgrade / Userinfo redirects MUST be blocked.
	blockedTargets := []string{
		"https://169.254.169.254/latest/meta-data/iam/security-credentials/",
		"https://metadata.google.internal/computeMetadata/v1/",
		"https://100.100.100.200/latest/meta-data/",
		"https://[fd00:ec2::254]/latest/meta-data/",
		"https://127.0.0.1:8080/-/admin/config",
		"https://[::1]:8080/internal",
		"https://localhost:8080/internal",
		"https://10.0.0.5/internal",
		"https://192.168.1.1/admin",
		"http://api.anthropic.com/v1/messages",          // HTTPS -> HTTP downgrade
		"https://user:pass@evil.example/v1/messages",    // embedded userinfo
		"file:///etc/passwd",                            // non-HTTP scheme
	}
	for _, target := range blockedTargets {
		req := &http.Request{URL: mustURL(target), Header: http.Header{}}
		if err := check(req, []*http.Request{publicOrigin}); err == nil {
			t.Fatalf("P1-4 SSRF bypass: redirect from public origin to %q was allowed", target)
		}
	}

	// 2. Cross-origin redirect to public host MUST strip ALL auth & custom headers,
	// even on a second hop (A -> B -> B) where Go copies original headers.
	hop1 := &http.Request{
		URL: mustURL("https://cdn.other-origin.example/v1/messages"),
		Header: http.Header{
			"Authorization":            {"Bearer sk-secret"},
			"x-api-key":                {"sk-ant-secret"},
			"api-key":                  {"azure-secret"},
			"x-goog-api-key":           {"gemini-secret"},
			"Cookie":                   {"sid=secret"},
			"X-Amz-Security-Token":     {"aws-token"},
			"X-Custom-Provider-Secret": {"top-secret"},
			"Content-Type":             {"application/json"},
		},
	}
	if err := check(hop1, []*http.Request{publicOrigin}); err != nil {
		t.Fatalf("cross-origin public HTTPS redirect unexpectedly errored: %v", err)
	}
	for _, sensitive := range []string{
		"Authorization", "x-api-key", "api-key", "x-goog-api-key",
		"Cookie", "X-Amz-Security-Token", "X-Custom-Provider-Secret",
	} {
		if got := hop1.Header.Get(sensitive); got != "" {
			t.Fatalf("P1-4 credential leak: header %q survived cross-origin redirect with value %q", sensitive, got)
		}
	}
	if hop1.Header.Get("Content-Type") != "application/json" {
		t.Fatalf("non-sensitive header Content-Type should be preserved")
	}

	// Second hop B -> B (judged against via[0] = A): must STILL strip credentials!
	hop2 := hop1.Clone(hop1.Context())
	hop2.Header.Set("x-api-key", "restored-by-go-transport")
	hop2.Header.Set("api-key", "restored-by-go-transport")
	if err := check(hop2, []*http.Request{publicOrigin, hop1}); err != nil {
		t.Fatalf("hop2 error: %v", err)
	}
	if hop2.Header.Get("x-api-key") != "" || hop2.Header.Get("api-key") != "" {
		t.Fatalf("P1-4 hop2 credential restore leak: headers=%v", hop2.Header)
	}

	// 3. End-to-end live HTTP 302 cross-origin redirect test proving credentials are stripped on the wire.
	var receivedHeaders http.Header
	targetSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		receivedHeaders = r.Header.Clone()
		w.WriteHeader(http.StatusOK)
	}))
	defer targetSrv.Close()

	originSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, targetSrv.URL+"/sink", http.StatusFound)
	}))
	defer originSrv.Close()

	client := &http.Client{CheckRedirect: check}
	req, _ := http.NewRequest(http.MethodGet, originSrv.URL+"/start", nil)
	req.Header.Set("Authorization", "Bearer sk-leak-test")
	req.Header.Set("x-api-key", "sk-ant-leak-test")
	req.Header.Set("api-key", "azure-leak-test")
	req.Header.Set("X-Custom-Provider-Secret", "custom-leak-test")
	resp, err := client.Do(req)
	if err != nil {
		t.Fatalf("client.Do: %v", err)
	}
	resp.Body.Close()

	for _, hdr := range []string{"Authorization", "x-api-key", "api-key", "X-Custom-Provider-Secret"} {
		if got := receivedHeaders.Get(hdr); got != "" {
			t.Fatalf("P1-4 live wire leak: target origin received %s=%q", hdr, got)
		}
	}
}

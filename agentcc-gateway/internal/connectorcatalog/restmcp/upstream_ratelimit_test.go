package restmcp

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/contracts/schematest"
)

func TestUpstreamRateLimitREST(t *testing.T) {
	for _, tc := range []struct {
		name    string
		status  int
		retry   string
		want    int
		limited bool
	}{
		{"delta", 429, "17", 17, true}, {"date", 429, time.Now().Add(120 * time.Second).UTC().Format(http.TimeFormat), 120, true},
		{"absent", 429, "", 0, true}, {"unavailable-retry", 503, "23", 23, true}, {"unavailable", 503, "", 0, false},
		{"invalid", 429, "vendor-private-header", 0, true}, {"invalid-503", 503, "vendor-private-header", 0, true},
		{"zero", 429, "0", 1, true}, {"large", 429, "7200", 3600, true}, {"past", 429, "Mon, 02 Jan 2006 15:04:05 GMT", 1, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fake := newVendorFake(t, func(w http.ResponseWriter, r *http.Request) {
				if tc.retry != "" {
					w.Header().Set("Retry-After", tc.retry)
				}
				w.Header().Set("X-Private", "vendor-private-header")
				w.WriteHeader(tc.status)
				fmt.Fprint(w, "vendor-private-body")
			})
			app := compileOne(t, cn4Catalog(t), "gmail")
			app.Tool("get_profile").retry = retryPolicy{} // no existing manifest retries in this fixture
			rt := startRuntime(t, []*App{app}, map[string]string{gmailOrigin: fake.URL})
			res := rt.callTool(t, "/gmail/mcp", testToken, "get_profile", map[string]any{})
			if !res.IsError {
				t.Fatal("expected error result")
			}
			raw := res.Meta["io.futureagi/error"]
			if !tc.limited {
				if len(raw) != 0 || !strings.Contains(res.Content[0].Text, "HTTP 503") {
					t.Fatalf("503 changed: %+v", res)
				}
				return
			}
			var obj struct {
				Code, Type, Message string
				Metadata            map[string]int
			}
			if err := json.Unmarshal(raw, &obj); err != nil {
				t.Fatalf("missing canonical error: %+v (%v)", res, err)
			}
			if obj.Code != "upstream_rate_limited" || obj.Type != "rate_limit_error" {
				t.Errorf("error %s", raw)
			}
			got := obj.Metadata["retry_after_s"]
			if got != tc.want && !(tc.name == "date" && got >= tc.want-2 && got <= tc.want) {
				t.Errorf("retry %d want %d", got, tc.want)
			}
			if tc.want == 0 && len(obj.Metadata) != 0 {
				t.Errorf("unexpected metadata %s", raw)
			}
			all, _ := json.Marshal(res)
			if strings.Contains(string(all), "vendor-private") {
				t.Errorf("vendor data escaped: %s", all)
			}
			if len(fake.requests()) != 1 {
				t.Errorf("%d requests, want one", len(fake.requests()))
			}
		})
	}
}

func TestUpstreamRateLimitRESTIgnoresBodyLimit(t *testing.T) {
	fake := newVendorFake(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Retry-After", "7")
		w.WriteHeader(429)
		fmt.Fprint(w, strings.Repeat("private", 100))
	})
	app := compileOne(t, cn4Catalog(t), "gmail")
	app.Tool("get_profile").retry = retryPolicy{}
	rt := startRuntime(t, []*App{app}, map[string]string{gmailOrigin: fake.URL}, func(o *Options) { o.MaxVendorBytes = 1 })
	res := rt.callTool(t, "/gmail/mcp", testToken, "get_profile", map[string]any{})
	if !strings.Contains(string(res.Meta["io.futureagi/error"]), `"upstream_rate_limited"`) {
		t.Fatalf("status lost to body read: %+v", res)
	}
}

// RL-03: with Gmail's manifest retry policy enabled (retry on 429/503,
// honorRetryAfter), a 429 whose body is oversized or truncated stays terminal,
// one request, as before the header-only fast path, and still answers the
// sanitized throttle. A complete 429 body keeps the manifest's retries.
func TestUpstreamRateLimitRESTIncompleteBodyIsTerminal(t *testing.T) {
	for _, tc := range []struct {
		name     string
		write    func(w http.ResponseWriter)
		requests int
	}{
		{"oversized", func(w http.ResponseWriter) {
			w.WriteHeader(429)
			fmt.Fprint(w, strings.Repeat("vendor-private-body", 100))
		}, 1},
		{"truncated", func(w http.ResponseWriter) {
			w.Header().Set("Content-Length", "100")
			w.WriteHeader(429)
			fmt.Fprint(w, "vendor-private")
		}, 1},
		{"complete", func(w http.ResponseWriter) {
			w.WriteHeader(429)
			fmt.Fprint(w, "vendor-private")
		}, maxAttempts},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fake := newVendorFake(t, func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Retry-After", "1")
				tc.write(w)
			})
			app := compileOne(t, cn4Catalog(t), "gmail")
			if p := app.Tool("get_profile").retry; !p.applies(429, false) || !p.honorRetryAfter {
				t.Fatalf("fixture lost Gmail's manifest retry policy: %+v", p)
			}
			rt := startRuntime(t, []*App{app}, map[string]string{gmailOrigin: fake.URL}, func(o *Options) { o.MaxVendorBytes = 64 })
			res := rt.callTool(t, "/gmail/mcp", testToken, "get_profile", map[string]any{})
			if n := len(fake.requests()); n != tc.requests {
				t.Errorf("%d requests, want %d", n, tc.requests)
			}
			var obj struct {
				Code     string
				Metadata map[string]int
			}
			if err := json.Unmarshal(res.Meta["io.futureagi/error"], &obj); err != nil || obj.Code != "upstream_rate_limited" || obj.Metadata["retry_after_s"] != 1 {
				t.Errorf("throttle classification lost: %+v (%v)", res, err)
			}
			if all, _ := json.Marshal(res); strings.Contains(string(all), "vendor-private") {
				t.Errorf("vendor data escaped: %s", all)
			}
		})
	}
}

// RL-04: the REST runtime's throttle error object is an mcp-denial-v1 Error.
func TestUpstreamRateLimitRESTMatchesContract(t *testing.T) {
	for _, retry := range []string{"17", ""} {
		fake := newVendorFake(t, func(w http.ResponseWriter, r *http.Request) {
			if retry != "" {
				w.Header().Set("Retry-After", retry)
			}
			w.WriteHeader(429)
		})
		app := compileOne(t, cn4Catalog(t), "gmail")
		app.Tool("get_profile").retry = retryPolicy{}
		rt := startRuntime(t, []*App{app}, map[string]string{gmailOrigin: fake.URL})
		res := rt.callTool(t, "/gmail/mcp", testToken, "get_profile", map[string]any{})
		var obj map[string]any
		if err := json.Unmarshal(res.Meta["io.futureagi/error"], &obj); err != nil {
			t.Fatalf("no error object: %+v", res)
		}
		if errs := schematest.ValidateDef(t, "mcp-denial-v1.schema.json", "Error", obj); len(errs) > 0 {
			t.Errorf("REST throttle (Retry-After %q) breaks mcp-denial-v1: %v", retry, errs)
		}
	}
}

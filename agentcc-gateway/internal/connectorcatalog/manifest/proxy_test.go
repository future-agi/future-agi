package manifest

import (
	"strings"
	"testing"
	"testing/fstest"
)

func proxyFixture(t *testing.T, fsys fstest.MapFS, declaration string) {
	t.Helper()
	edit(t, fsys, "apps/linear/providers/linear-mcp.yaml", "x-gateway: { timeoutMs: 30000 }", "x-gateway: { timeoutMs: 30000, proxy: "+declaration+" }")
}

func TestProxyDeclarationLoader(t *testing.T) {
	for _, tc := range []struct {
		name, declaration string
		valid             bool
	}{
		{"valid", `{baseUrl: "https://api.linear.app/v1", allowedMethods: [GET, POST, PUT, PATCH, DELETE], maxRequestBytes: 1024, maxResponseBytes: 2048}`, true},
		{"defaults", `{baseUrl: "https://api.linear.app", allowedMethods: [GET]}`, true},
		{"http", `{baseUrl: "http://api.linear.app", allowedMethods: [GET]}`, false},
		{"variable", `{baseUrl: "https://{tenant}.linear.app", allowedMethods: [GET]}`, false},
		{"userinfo", `{baseUrl: "https://user@api.linear.app", allowedMethods: [GET]}`, false},
		{"query", `{baseUrl: "https://api.linear.app?target=other", allowedMethods: [GET]}`, false},
		{"fragment", `{baseUrl: "https://api.linear.app/#part", allowedMethods: [GET]}`, false},
		{"private", `{baseUrl: "https://127.0.0.1", allowedMethods: [GET]}`, false},
		{"traversal", `{baseUrl: "https://api.linear.app/a/../b", allowedMethods: [GET]}`, false},
		{"encoded-base", `{baseUrl: "https://api.linear.app/%2e%2e", allowedMethods: [GET]}`, false},
		{"empty-methods", `{baseUrl: "https://api.linear.app", allowedMethods: []}`, false},
		{"trace", `{baseUrl: "https://api.linear.app", allowedMethods: [TRACE]}`, false},
		{"duplicate", `{baseUrl: "https://api.linear.app", allowedMethods: [GET, GET]}`, false},
		{"zero-cap", `{baseUrl: "https://api.linear.app", allowedMethods: [GET], maxRequestBytes: 0}`, false},
		{"large-cap", `{baseUrl: "https://api.linear.app", allowedMethods: [GET], maxResponseBytes: 8388609}`, false},
		{"unknown", `{baseUrl: "https://api.linear.app", allowedMethods: [GET], host: other}`, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fsys := fixture(t)
			proxyFixture(t, fsys, tc.declaration)
			cat, err := LoadDir(fsys)
			if (err == nil) != tc.valid {
				t.Fatalf("valid=%v, error=%v", tc.valid, err)
			}
			if tc.valid && cat.App("linear").Provider("linear-mcp").XGateway.Proxy == nil {
				t.Fatal("loader lost proxy declaration")
			}
		})
	}
}

func TestProxySemver(t *testing.T) {
	const one = `{baseUrl: "https://api.linear.app/v1", allowedMethods: [GET]}`
	const two = `{baseUrl: "https://api.linear.app/v1", allowedMethods: [GET, POST]}`
	for _, tc := range []struct {
		name, before, after string
		want                Bump
	}{
		{"added", "", one, BumpMinor},
		{"base-changed", one, strings.Replace(one, "/v1", "/v2", 1), BumpMajor},
		{"narrowed", two, one, BumpMajor},
		{"widened", one, two, BumpMinor},
		{"removed", one, "", BumpMajor},
		{"reordered", two, strings.Replace(two, "GET, POST", "POST, GET", 1), BumpPatch},
	} {
		t.Run(tc.name, func(t *testing.T) {
			setup := func(t *testing.T, fsys fstest.MapFS) {
				if tc.before != "" {
					proxyFixture(t, fsys, tc.before)
				}
			}
			ch := diffEdits(t, "linear/linear-mcp", setup, func(t *testing.T, fsys fstest.MapFS) {
				if tc.before != "" {
					edit(t, fsys, "apps/linear/providers/linear-mcp.yaml", ", proxy: "+tc.before, "")
				}
				if tc.after != "" {
					proxyFixture(t, fsys, tc.after)
				}
			})
			if ch.Bump != tc.want {
				t.Fatalf("bump=%v reasons=%v, want %v", ch.Bump, ch.Reasons, tc.want)
			}
		})
	}
}

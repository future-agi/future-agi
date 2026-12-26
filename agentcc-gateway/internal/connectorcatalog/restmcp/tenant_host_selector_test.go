package restmcp

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
)

func TestTenantSpecificRESTAppsRequireAndValidateHostSelector(t *testing.T) {
	cat, err := connectors.Embedded()
	if err != nil {
		t.Fatalf("Embedded: %v", err)
	}

	cases := []struct {
		appID      string
		hostHeader string
		validHost  string
		alsoValid  []string
		badHosts   []string
		headers    map[string]string
	}{
		{
			appID:      "okta",
			hostHeader: "X-Okta-Domain-URL",
			validHost:  "https://acme.okta.com",
			badHosts:   []string{"http://acme.okta.com", "https://169.254.169.254", "https://evil.example.com", "https://acme.okta.com/path"},
			headers:    map[string]string{"Authorization": "SSWS okta-token-12345"},
		},
		{
			appID:      "auth0",
			hostHeader: "X-Auth0-Tenant-URL",
			validHost:  "https://acme.us.auth0.com",
			badHosts:   []string{"http://acme.us.auth0.com", "https://127.0.0.1", "https://auth0.com.evil.test"},
			headers:    map[string]string{"Authorization": "Bearer auth0-token-12345"},
		},
		{
			appID:      "jira",
			hostHeader: "X-Jira-Site-URL",
			validHost:  "https://acme.atlassian.net",
			badHosts:   []string{"http://acme.atlassian.net", "https://10.0.0.1", "https://evil.atlassian.org"},
			headers:    map[string]string{"X-Atlassian-Email": "dev@acme.test", "X-Atlassian-API-Token": "atlassian-tok-12345"},
		},
		{
			appID:      "confluence",
			hostHeader: "X-Confluence-Site-URL",
			validHost:  "https://acme.atlassian.net",
			badHosts:   []string{"http://acme.atlassian.net", "https://169.254.169.254", "https://evil.test"},
			headers:    map[string]string{"X-Atlassian-Email": "dev@acme.test", "X-Atlassian-API-Token": "atlassian-tok-12345"},
		},
		{
			appID:      "elasticsearch",
			hostHeader: "X-Elasticsearch-URL",
			validHost:  "https://es.acme-corp.com",
			alsoValid:  []string{"https://cluster1.es.io"},
			badHosts:   []string{"http://es.acme-corp.com", "https://127.0.0.1", "https://169.254.169.254", "https://es.acme-corp.com/path", "https://your-cluster.es.io", "https://es"},
			headers:    map[string]string{"Authorization": "ApiKey es-key-12345"},
		},
		{
			appID:      "ghost-cms",
			hostHeader: "X-Ghost-Site-URL",
			validHost:  "https://blog.acme-corp.com",
			alsoValid:  []string{"https://blog.ghost.io"},
			badHosts:   []string{"http://blog.acme-corp.com", "https://127.0.0.1", "https://169.254.169.254", "https://blog.acme-corp.com/path", "https://your-publication.ghost.io"},
			headers:    map[string]string{"Authorization": "Ghost ghost-jwt-12345"},
		},
		{
			appID:      "metabase",
			hostHeader: "X-Metabase-URL",
			validHost:  "https://bi.acme-corp.com",
			alsoValid:  []string{"https://acme.metabaseapp.com"},
			badHosts:   []string{"http://bi.acme-corp.com", "https://169.254.169.254", "https://10.0.0.1", "https://bi.acme-corp.com/path", "https://your-workspace.metabaseapp.com"},
			headers:    map[string]string{"x-api-key": "mb-key-12345"},
		},
		{
			appID:      "woocommerce",
			hostHeader: "X-WooCommerce-Store-URL",
			validHost:  "https://shop.acme-goods.com",
			alsoValid:  []string{"https://store.acme-goods.co.uk"},
			badHosts:   []string{"http://shop.acme-goods.com", "https://127.0.0.1", "https://169.254.169.254", "https://shop.acme-goods.com/path", "https://your-store.woocommerce.com", "https://shop"},
			headers:    map[string]string{"Authorization": "Bearer wc-tok-12345"},
		},
	}

	for _, tc := range cases {
		t.Run(tc.appID, func(t *testing.T) {
			app := cat.Records.App(tc.appID)
			if app == nil {
				t.Fatalf("missing app %s", tc.appID)
			}
			prov := app.Provider("futureagi-rest")
			if prov == nil {
				t.Fatalf("missing futureagi-rest provider for %s", tc.appID)
			}
			spec, err := compileCredential(app.ID, app.Vendor.Domains, prov.Auth)
			if err != nil {
				t.Fatalf("compileCredential(%s): %v", tc.appID, err)
			}
			if spec.host == nil || spec.host.name != tc.hostHeader {
				t.Fatalf("%s spec.host = %+v, want header %q", tc.appID, spec.host, tc.hostHeader)
			}

			// Valid tenant host + credentials extract cleanly.
			req := httptest.NewRequest(http.MethodPost, "https://connectors.test/"+tc.appID+"/mcp", nil)
			req.Header.Set(tc.hostHeader, tc.validHost)
			for k, v := range tc.headers {
				req.Header.Set(k, v)
			}
			cred, ch := spec.extract(req)
			if ch != nil || cred == nil || cred.host == nil {
				t.Fatalf("%s valid extract failed: cred=%v ch=%+v", tc.appID, cred, ch)
			}
			if cred.host.origin != tc.validHost {
				t.Fatalf("%s host origin = %q, want %q", tc.appID, cred.host.origin, tc.validHost)
			}
			for _, good := range tc.alsoValid {
				reqGood := httptest.NewRequest(http.MethodPost, "https://connectors.test/"+tc.appID+"/mcp", nil)
				reqGood.Header.Set(tc.hostHeader, good)
				for k, v := range tc.headers {
					reqGood.Header.Set(k, v)
				}
				if cred, ch := spec.extract(reqGood); ch != nil || cred == nil || cred.host == nil || cred.host.origin != good {
					t.Fatalf("%s host %q should be accepted: cred=%v ch=%+v", tc.appID, good, cred, ch)
				}
			}

			// Missing host header is refused.
			reqMissing := httptest.NewRequest(http.MethodPost, "https://connectors.test/"+tc.appID+"/mcp", nil)
			for k, v := range tc.headers {
				reqMissing.Header.Set(k, v)
			}
			if cred, ch := spec.extract(reqMissing); cred != nil || ch == nil {
				t.Fatalf("%s missing host should be challenged", tc.appID)
			}

			// SSRF / off-domain hosts are refused with 400.
			for _, bad := range tc.badHosts {
				reqBad := httptest.NewRequest(http.MethodPost, "https://connectors.test/"+tc.appID+"/mcp", nil)
				reqBad.Header.Set(tc.hostHeader, bad)
				for k, v := range tc.headers {
					reqBad.Header.Set(k, v)
				}
				if cred, ch := spec.extract(reqBad); cred != nil || ch == nil || ch.status != http.StatusBadRequest {
					t.Fatalf("%s bad host %q: want 400 refusal, got cred=%v ch=%+v", tc.appID, bad, cred, ch)
				}
			}
		})
	}
}

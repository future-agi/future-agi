package manifest

import (
	"os"
	"reflect"
	"slices"
	"testing"
)

const batch3FetchedAt = "2026-11-21"

// TestRepoCatalogDeclaresVendorAPIProxiesBatch3 pins destinations and the
// documented method subset on API-key records whose single credential is the
// vendor's documented REST credential, without changing how it authenticates.
func TestRepoCatalogDeclaresVendorAPIProxiesBatch3(t *testing.T) {
	cat, err := validateRepoCatalog(os.DirFS(repoCatalogRoot))
	if err != nil {
		t.Fatalf("catalog/connectors is not valid:\n%v", err)
	}
	for _, c := range []struct {
		app, provider            string
		baseURL                  string
		methods                  []string
		previousVersion, version string
		header, prefix           string
		baseSource, authSource   string
		methodSources            []string
	}{
		{
			app: "apify", provider: "api-key",
			baseURL: "https://api.apify.com", methods: []string{"GET", "POST", "PUT", "DELETE"},
			previousVersion: "1.1.0", version: "1.2.0",
			header: "Authorization", prefix: "Bearer ",
			baseSource: "https://docs.apify.com/api/v2",
			authSource: "https://docs.apify.com/api/v2",
			methodSources: []string{
				"https://docs.apify.com/api/v2/acts-get",
				"https://docs.apify.com/api/v2/acts-post",
				"https://docs.apify.com/api/v2/act-put",
				"https://docs.apify.com/api/v2/act-delete",
			},
		},
		{
			app: "vapi", provider: "api-key",
			baseURL: "https://api.vapi.ai", methods: []string{"GET", "POST", "PATCH", "DELETE"},
			previousVersion: "1.1.0", version: "1.2.0",
			header: "Authorization", prefix: "Bearer ",
			baseSource: "https://docs.vapi.ai/api-reference/assistants/list",
			authSource: "https://docs.vapi.ai/api-reference/assistants/list",
			methodSources: []string{
				"https://docs.vapi.ai/api-reference/assistants/list",
				"https://docs.vapi.ai/api-reference/assistants/create",
				"https://docs.vapi.ai/api-reference/assistants/update",
				"https://docs.vapi.ai/api-reference/assistants/delete",
			},
		},
		{
			app: "retell-ai", provider: "api-key",
			baseURL: "https://api.retellai.com", methods: []string{"GET", "POST", "PATCH", "DELETE"},
			previousVersion: "1.1.0", version: "1.2.0",
			header: "Authorization", prefix: "Bearer ",
			baseSource: "https://docs.retellai.com/api-references/get-agent",
			authSource: "https://docs.retellai.com/api-references/get-agent",
			methodSources: []string{
				"https://docs.retellai.com/api-references/get-agent",
				"https://docs.retellai.com/api-references/create-agent",
				"https://docs.retellai.com/api-references/update-agent",
				"https://docs.retellai.com/api-references/delete-agent",
			},
		},
		{
			app: "readme", provider: "api-key",
			baseURL: "https://api.readme.com/v2", methods: []string{"GET", "POST", "PATCH", "DELETE"},
			previousVersion: "1.0.0", version: "1.1.0",
			header: "Authorization", prefix: "Bearer ",
			baseSource: "https://docs.readme.com/main/reference/getapikeys.md",
			authSource: "https://docs.readme.com/main/reference/intro/authentication.md",
			methodSources: []string{
				"https://docs.readme.com/main/reference/getapikeys.md",
				"https://docs.readme.com/main/reference/createapikey.md",
				"https://docs.readme.com/main/reference/updateapikey.md",
				"https://docs.readme.com/main/reference/deleteapikey.md",
			},
		},
		{
			app: "courier", provider: "api-key",
			baseURL: "https://api.courier.com", methods: []string{"GET", "POST", "PUT", "PATCH", "DELETE"},
			previousVersion: "1.0.0", version: "1.1.0",
			header: "Authorization", prefix: "Bearer ",
			baseSource: "https://www.courier.com/docs/api-reference/authentication.md",
			authSource: "https://www.courier.com/docs/api-reference/authentication.md",
			methodSources: []string{
				"https://www.courier.com/docs/api-reference/brands/list-brands.md",
				"https://www.courier.com/docs/api-reference/send/send-a-message.md",
				"https://www.courier.com/docs/api-reference/brands/replace-a-brand.md",
				"https://www.courier.com/docs/api-reference/user-profiles/update-a-profile.md",
				"https://www.courier.com/docs/api-reference/brands/delete-a-brand.md",
			},
		},
		{
			app: "incident-io", provider: "api-key",
			baseURL: "https://api.incident.io", methods: []string{"GET", "POST", "PUT", "PATCH", "DELETE"},
			previousVersion: "1.1.0", version: "1.2.0",
			header: "Authorization", prefix: "Bearer ",
			baseSource: "https://api-docs.incident.io/",
			authSource: "https://api-docs.incident.io/",
			methodSources: []string{
				"https://api-docs.incident.io/api-reference/incidents-v2/list",
				"https://api-docs.incident.io/api-reference/incidents-v2/create",
				"https://api-docs.incident.io/api-reference/custom-fields-v2/update",
				"https://api-docs.incident.io/api-reference/incident-timeline-items-v2/update",
				"https://api-docs.incident.io/api-reference/custom-fields-v2/delete",
			},
		},
		{
			app: "typefully", provider: "api-key",
			baseURL: "https://api.typefully.com", methods: []string{"GET", "POST", "PUT", "PATCH", "DELETE"},
			previousVersion: "1.1.0", version: "1.2.0",
			header: "Authorization", prefix: "Bearer ",
			baseSource: "https://typefully.com/docs/api",
			authSource: "https://typefully.com/docs/api",
			methodSources: []string{
				"https://typefully.com/docs/api",
				"https://typefully.com/docs/api",
				"https://typefully.com/docs/api",
				"https://typefully.com/docs/api",
				"https://typefully.com/docs/api",
			},
		},
	} {
		t.Run(c.app+"/"+c.provider, func(t *testing.T) {
			app := cat.App(c.app)
			if app == nil {
				t.Fatalf("no app %s", c.app)
			}
			p := app.Provider(c.provider)
			if p == nil {
				t.Fatalf("app %s has no provider %s", c.app, c.provider)
			}
			if p.Auth.Kind != AuthAPIKey || len(p.Auth.CredentialParts) != 1 {
				t.Fatal("proxy requires the existing single API-key credential")
			}
			part := p.Auth.CredentialParts[0]
			if part.In != "header" || part.Name != c.header || part.Prefix != c.prefix || !part.Secret {
				t.Fatal("credential placement must match the documented REST authentication")
			}
			if p.XGateway == nil || p.XGateway.Proxy == nil {
				t.Fatal("provider has no x-gateway.proxy declaration")
			}
			proxy := p.XGateway.Proxy
			if proxy.BaseURL != c.baseURL || !slices.Equal(proxy.AllowedMethods, c.methods) {
				t.Errorf("proxy baseUrl %q methods %v; want %q %v", proxy.BaseURL, proxy.AllowedMethods, c.baseURL, c.methods)
			}
			if err := proxy.Validate(); err != nil {
				t.Errorf("invalid proxy declaration: %v", err)
			}
			if proxy.MaxRequestBytes != 0 || proxy.MaxResponseBytes != 0 {
				t.Error("proxy caps must retain the runtime's defaults")
			}
			requireSource := func(fact, url string) {
				t.Helper()
				if !slices.ContainsFunc(p.Sources, func(s Source) bool {
					return s.Fact == fact && s.URL == url && s.FetchedAt == batch3FetchedAt
				}) {
					t.Errorf("missing %s source for %s: %s", batch3FetchedAt, fact, url)
				}
			}
			requireSource("x-gateway.proxy.baseUrl", c.baseSource)
			requireSource("auth.credentialParts", c.authSource)
			for _, url := range c.methodSources {
				requireSource("x-gateway.proxy.allowedMethods", url)
			}
			if p.Version != c.version {
				t.Errorf("version %s; want minor bump to %s", p.Version, c.version)
			}
			before := *p
			gatewayBefore := *p.XGateway
			gatewayBefore.Proxy = nil
			before.XGateway = &gatewayBefore
			before.Version = c.previousVersion
			if err := CheckVersionBump(&before, p); err != nil {
				t.Errorf("proxy addition requires a minor version bump: %v", err)
			}
		})
	}
}

// The same API hostname, or a similar scheme, does not establish that a
// record's credential is the REST credential. These stay undeclared.
func TestRepoCatalogBatch3LeavesUnprovenProxiesUndeclared(t *testing.T) {
	cat, err := validateRepoCatalog(os.DirFS(repoCatalogRoot))
	if err != nil {
		t.Fatalf("catalog/connectors is not valid:\n%v", err)
	}
	for _, c := range []struct{ app, provider, reason string }{
		{"circleci", "api-key", "REST v2 documents the Circle-Token header, not the record's Authorization bearer"},
		{"pulumi", "api-key", "REST documents Authorization: token, not Bearer"},
		{"lokalise", "api-key", "REST documents X-Api-Token, not the record's header"},
		{"cronitor", "api-key", "REST documents HTTP Basic, the record's key is an SDK integration key sent as Bearer"},
		{"deepgram", "api-key", "key is for a docs-search MCP and REST documents Token, not Bearer"},
		{"assemblyai", "api-key", "REST documents a bare Authorization key, the record sends a Bearer MCP key"},
		{"linear", "api-key", "personal API keys are sent without a prefix and the record's credential differs"},
		{"monday-com", "api-token", "token is a bare Authorization value for a GraphQL endpoint with no documented method subset"},
		{"smartsheet", "api-key", "regional tokens are not interchangeable and the REST host is per region"},
		{"honeycomb", "api-key", "keys are per region and the record is the US MCP endpoint only"},
		{"hcp-terraform", "api-key", "the record supports only US HCP Terraform and not other regions"},
		{"brevo", "api-key", "the record needs an MCP server API key, not a regular API key"},
		{"fal-ai", "api-key", "the relisting test pins this record at 1.1.0"},
		{"statsig", "api-key", "the relisting test pins this record at 1.1.0"},
		{"knock", "api-key", "the new-connector test pins this record at 1.0.0"},
		{"dub", "api-key", "the record's header is documented only for the MCP server"},
		{"rebrandly", "api-key", "the record's header is the MCP-specific one, not the REST apikey header"},
	} {
		t.Run(c.app+"/"+c.provider, func(t *testing.T) {
			app := cat.App(c.app)
			if app == nil {
				t.Fatalf("no app %s", c.app)
			}
			p := app.Provider(c.provider)
			if p == nil {
				t.Fatalf("app %s has no provider %s", c.app, c.provider)
			}
			if p.XGateway != nil && p.XGateway.Proxy != nil {
				t.Errorf("proxy declared: %s", c.reason)
			}
		})
	}
}

// Vendor webhook descriptors, not a claim that a record's credential
// provisions a webhook or that a runtime adapter is installed and authorized.
func TestRepoCatalogDeclaresVendorWebhookTriggersBatch3(t *testing.T) {
	cat, err := validateRepoCatalog(os.DirFS(repoCatalogRoot))
	if err != nil {
		t.Fatalf("catalog/connectors is not valid:\n%v", err)
	}
	const (
		typeformSecure  = "https://www.typeform.com/developers/webhooks/secure-your-webhooks/"
		typeformPayload = "https://www.typeform.com/developers/webhooks/example-payload/"
		notionWebhooks  = "https://developers.notion.com/reference/webhooks"
		notionEvents    = "https://developers.notion.com/reference/webhooks-events-delivery"
	)
	payloadFacts := []string{"payload.eventIdPointer", "payload.eventTypePointer", "payload.identitySource"}
	sigFacts := []string{"signature.scheme", "signature.header", "signature.prefix", "signature.format"}
	for _, c := range []struct {
		app, provider   string
		previousVersion string
		header, prefix  string
		format, enc     string
		payload         TriggerPayload
		events          map[string]string
		eventSource     map[string]string
		signatureSource string
		payloadSource   string
		deliverySource  string
	}{
		{
			app: "typeform", provider: "mcp", previousVersion: "2.0.0",
			header: "Typeform-Signature", prefix: "sha256=", format: "raw", enc: "base64",
			payload:         TriggerPayload{EventIDPointer: "/event_id", EventTypePointer: "/event_type", IdentitySource: "payload"},
			events:          map[string]string{"form_response": "Webhooks deliver the responses to your typeforms in JSON format."},
			eventSource:     map[string]string{"form_response": typeformPayload},
			signatureSource: typeformSecure, payloadSource: typeformPayload, deliverySource: typeformSecure,
		},
		{
			app: "notion", provider: "mcp", previousVersion: "1.0.1",
			header: "X-Notion-Signature", prefix: "sha256=", format: "raw",
			payload: TriggerPayload{EventIDPointer: "/id", EventTypePointer: "/type", IdentitySource: "payload"},
			events: map[string]string{
				"page.created":         "Triggered when a new page is created.",
				"page.content_updated": "Triggered when the content of a page changes \u2014 for example adding or removing a block on the page.",
				"page.deleted":         "Triggered when a page is moved to the trash.",
			},
			eventSource:     map[string]string{"page.created": notionEvents, "page.content_updated": notionEvents, "page.deleted": notionEvents},
			signatureSource: notionWebhooks, payloadSource: notionEvents, deliverySource: notionWebhooks,
		},
	} {
		t.Run(c.app+"/"+c.provider, func(t *testing.T) {
			app := cat.App(c.app)
			if app == nil {
				t.Fatalf("no app %s", c.app)
			}
			p := app.Provider(c.provider)
			if p == nil || p.Triggers == nil {
				t.Fatalf("provider %s has no trigger declarations", c.provider)
			}
			if len(p.Triggers.Events) != len(c.events) {
				t.Fatalf("got %d events, want %d", len(p.Triggers.Events), len(c.events))
			}
			seen := map[string]bool{}
			for _, event := range p.Triggers.Events {
				t.Run(event.Event, func(t *testing.T) {
					description, ok := c.events[event.Event]
					if !ok || seen[event.Event] {
						t.Fatalf("unexpected or repeated event %q", event.Event)
					}
					seen[event.Event] = true
					if event.Description != description || event.Delivery != "webhook" {
						t.Errorf("description/delivery = %q/%q, want %q/webhook", event.Description, event.Delivery, description)
					}
					sig := event.Signature
					if sig.Scheme != "hmac-sha256" || sig.Header != c.header || sig.Prefix == nil || *sig.Prefix != c.prefix || sig.Format != c.format || sig.Encoding != c.enc {
						t.Errorf("signature = %+v; want hmac-sha256, %s, %q, %s, %q", sig, c.header, c.prefix, c.format, c.enc)
					}
					if event.Payload != c.payload {
						t.Errorf("payload = %+v, want %+v", event.Payload, c.payload)
					}
					if len(event.FilterSchema) != 0 {
						t.Error("these descriptors must not invent a filter contract")
					}
					want := map[string]string{"event": c.eventSource[event.Event], "description": c.eventSource[event.Event], "delivery": c.deliverySource}
					for _, f := range sigFacts {
						want[f] = c.signatureSource
					}
					if c.enc != "" {
						want["signature.encoding"] = c.signatureSource
					}
					for _, f := range payloadFacts {
						want[f] = c.payloadSource
					}
					if len(event.Sources) != len(want) {
						t.Errorf("got %d sources, want %d event-local facts", len(event.Sources), len(want))
					}
					cited := map[string]bool{}
					for _, source := range event.Sources {
						url, ok := want[source.Fact]
						if !ok || cited[source.Fact] || source.URL != url || source.FetchedAt != batch3FetchedAt || !VendorOwned(app, source.URL) {
							t.Errorf("unexpected, duplicate, stale or nonvendor citation: %+v", source)
						}
						cited[source.Fact] = true
					}
					for fact := range want {
						if !cited[fact] {
							t.Errorf("missing event-local citation for %s", fact)
						}
					}
					selected := TriggerEvents(app, p, func(e TriggerEvent) bool { return e.Event == event.Event })
					if len(selected) != 1 || !reflect.DeepEqual(selected[0], event) {
						t.Errorf("authorized event not discoverable unchanged: %+v", selected)
					}
				})
			}
			for name := range c.events {
				if !seen[name] {
					t.Errorf("missing event %s", name)
				}
			}
			if got := TriggerEvents(app, p, func(TriggerEvent) bool { return true }); !reflect.DeepEqual(got, p.Triggers.Events) {
				t.Errorf("authorized discovery = %+v, want %+v", got, p.Triggers.Events)
			}
			for _, adapter := range []func(TriggerEvent) bool{nil, func(TriggerEvent) bool { return false }} {
				if got := TriggerEvents(app, p, adapter); len(got) != 0 {
					t.Errorf("unavailable or unauthorized adapter exposed events: %+v", got)
				}
			}
			before := *p
			before.Triggers = nil
			before.Version = c.previousVersion
			change, err := SemverDiff(&before, p)
			if err != nil || change.Bump != BumpMinor {
				t.Errorf("first trigger block must require a minor bump: %+v, %v", change, err)
			}
			if err := CheckVersionBump(&before, p); err != nil {
				t.Errorf("trigger addition requires a minor version bump: %v", err)
			}
		})
	}
}

// Vendors whose signing the gateway does not verify get no declaration.
func TestRepoCatalogBatch3LeavesUnverifiableTriggersUndeclared(t *testing.T) {
	cat, err := validateRepoCatalog(os.DirFS(repoCatalogRoot))
	if err != nil {
		t.Fatalf("catalog/connectors is not valid:\n%v", err)
	}
	for _, c := range []struct{ app, provider, reason string }{
		{"mux", "api-key", "the relisting test pins this record at 1.1.0"},
		{"intercom", "api-key", "HMAC-SHA1"},
		{"vercel", "mcp", "HMAC-SHA1"},
		{"zendesk", "mcp", "timestamp plus body in a second header"},
		{"hubspot", "mcp", "method, URI, body and timestamp concatenation"},
		{"zoom", "mcp", "v0 timestamp:body concatenation"},
		{"webflow", "mcp", "timestamp:body concatenation"},
		{"square", "mcp", "notification URL plus body"},
		{"netlify", "mcp", "JWS in the signature header"},
		{"monday-com", "mcp", "JWT in the Authorization header"},
		{"pagerduty", "api-key", "multiple comma-joined signatures"},
		{"circleci", "api-key", "multiple comma-joined signatures"},
		{"buildkite", "api-key", "composite timestamp and signature header"},
		{"paddle", "api-key", "ts and h1 in one header"},
		{"render", "api-key", "webhook id, timestamp and body concatenation"},
		{"discord", "futureagi-rest", "Ed25519"},
		{"sendgrid", "futureagi-rest", "ECDSA"},
		{"calendly", "mcp", "unverifiable docs and no unique event id"},
		{"clickup", "mcp", "no single event id"},
		{"asana", "mcp", "no event id or type in the body"},
	} {
		t.Run(c.app+"/"+c.provider, func(t *testing.T) {
			app := cat.App(c.app)
			if app == nil {
				t.Fatalf("no app %s", c.app)
			}
			p := app.Provider(c.provider)
			if p == nil {
				t.Skipf("no provider %s", c.provider)
			}
			if p.Triggers != nil {
				t.Errorf("triggers declared: %s", c.reason)
			}
		})
	}
}

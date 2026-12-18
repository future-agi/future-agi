package manifest

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"slices"
	"strings"
)

// ToolListTokenBudget caps the estimated size of a provider's tools/list,
// in tokens, for tools we author (an operations source) and for tier
// optimized. No figure exists in the plans; this one is our own choice. A vendor's own server is measured, not refused.
const ToolListTokenBudget = 20000

// protocolScopes are OpenID Connect scopes a connection asks for that no
// tool needs (refresh tokens and the user's identity).
var protocolScopes = []string{"openid", "offline_access", "profile", "email"}

// draft2020 is the one JSON Schema dialect a tool schema may declare.
const draft2020 = "https://json-schema.org/draft/2020-12/schema"

// legacyKeywords are draft-07 and older keywords that 2020-12 replaced.
var legacyKeywords = map[string]string{
	"definitions":      "JSON Schema 2020-12 replaced with $defs",
	"dependencies":     "JSON Schema 2020-12 split into dependentRequired and dependentSchemas",
	"additionalItems":  "JSON Schema 2020-12 replaced with items",
	"$recursiveRef":    "JSON Schema 2020-12 replaced with $dynamicRef",
	"$recursiveAnchor": "JSON Schema 2020-12 replaced with $dynamicAnchor",
}

// CheckL1 runs L1, the static tool contract, over an L0-clean catalog: the
// four annotations agree, a write tool is never auto and a destructive one
// is denied by default, schemas are JSON Schema 2020-12, an
// operations source names each REST call, an oauth2 provider's tool scopes
// together equal the scopes it requests, and our own tools fit the
// tools/list token budget. The semver diff is SemverDiff, run against the
// last published version.
func CheckL1(c *Catalog) error {
	var errs []error
	for _, a := range c.Apps {
		for _, p := range a.Providers {
			errs = append(errs, checkProviderL1(p)...)
		}
	}
	return errors.Join(errs...)
}

func checkProviderL1(p *Provider) []error {
	var errs []error
	tools := p.AllTools()
	for i, t := range tools {
		path := p.toolFile(i)
		fail := func(format string, args ...any) {
			errs = append(errs, fmt.Errorf("%s: %s", path, fmt.Sprintf(format, args...)))
		}
		ann := t.Annotations
		if ann.ReadOnlyHint && ann.DestructiveHint {
			fail("tool %s is readOnlyHint and destructiveHint at once", t.Name)
		}
		posture := t.EffectivePosture(p.Tools.DefaultPosture)
		switch {
		case ann.DestructiveHint && posture != PostureDeny && !isGraphQLMutationTool(t):
			fail("tool %s is destructive, so its posture is deny", t.Name)
		case !ann.ReadOnlyHint && posture == PostureAuto:
			fail("tool %s writes, so its posture is ask or deny, not auto", t.Name)
		}
		for _, s := range []struct {
			name string
			doc  json.RawMessage
		}{{"inputSchema", t.InputSchema}, {"outputSchema", t.OutputSchema}} {
			if len(s.doc) > 0 {
				for _, msg := range schemaDialect(s.name, s.doc) {
					fail("tool %s: %s", t.Name, msg)
				}
			}
		}
		if p.Tools.Source == ToolsOperations {
			if t.Operation == nil {
				fail("tool %s has no operation; every tool of an operations source names its REST call", t.Name)
			}
			if t.Description == "" {
				fail("tool %s has no description", t.Name)
			}
			if len(t.InputSchema) == 0 {
				fail("tool %s has no inputSchema", t.Name)
			}
		} else if t.Operation != nil || t.Response != nil {
			fail("tool %s has an operation, but only an operations source makes REST calls", t.Name)
		}
	}
	errs = append(errs, checkScopeUnion(p, tools)...)
	errs = append(errs, checkRestDemoOrigins(p, tools)...)
	errs = append(errs, checkRestSpecQuality(p, tools)...)
	if p.Tools.Source == ToolsOperations || p.Quality.Tier == "optimized" {
		if n := ToolListTokens(tools); n > ToolListTokenBudget {
			errs = append(errs, fmt.Errorf("%s: tools/list is about %d tokens; the budget is %d", p.path, n, ToolListTokenBudget))
		}
	}
	return errs
}

// knownFixedNonCustomerHosts lists public project/community instances and vendor
// test environments that must never receive customer credentials as a fixed REST
// x-origin without customer host selection.
var knownFixedNonCustomerHosts = map[string]string{
	"moodledemo.net":                 "public demo host",
	"ci.jenkins.io":                  "public Jenkins project instance",
	"meta.discourse.org":             "public Discourse community instance",
	"dev.coder.com":                  "public Coder development instance",
	"codeberg.org":                   "public Forgejo hosting instance",
	"try.access.worldpay.com":        "vendor test/try environment",
	"demo.goharbor.io":               "public Harbor demo instance",
	"registry.goharbor.io":           "public Harbor registry instance",
	"ci.woodpecker-ci.org":           "public Woodpecker CI project instance",
	"gerrit-review.googlesource.com": "public Gerrit project instance",
}

// selfHostedAppIDs lists self-hosted products whose active REST providers carry
// customer credentials and therefore MUST declare a customer host_selector
// credential part instead of routing to a single hard-coded origin. That part
// must use hostMatch "self_hosted": customers run these products on their own
// domains, so a vendor-domain allowlist would refuse every real instance.
var selfHostedAppIDs = map[string]bool{
	"jenkins":            true,
	"discourse":          true,
	"coder":              true,
	"coder-workspaces":   true,
	"forgejo":            true,
	"gitea":              true,
	"harbor":             true,
	"harbor-registry":    true,
	"moodle":             true,
	"moodle-lms":         true,
	"nextcloud":          true,
	"mattermost":         true,
	"orthanc-dicom":      true,
	"sonarqube":          true,
	"argocd":             true,
	"grafana":            true,
	"prometheus":         true,
	"prometheus-api":     true,
	"backstage":          true,
	"backstage-spotify":  true,
	"gitlab-self-hosted": true,
	"woocommerce":        true,
	"ghost-cms":          true,
	"metabase":           true,
	"elasticsearch":      true,
}

func matchesHostOrSubdomain(host, blocked string) bool {
	return host == blocked || strings.HasSuffix(host, "."+blocked)
}

// knownProductionDevHosts are official production SaaS API origins whose
// canonical vendor hostname uses a "dev" label (e.g. Microsoft Azure DevOps).
var knownProductionDevHosts = map[string]bool{
	"dev.azure.com":     true,
	"dev.to":            true,
	"dev.dixa.io":       true,
	"dev.slicktext.com": true,
	"dev.zuplo.com":     true,
}

func isNonProductionHostLabel(label string) bool {
	switch label {
	case "demo", "sandbox", "example", "try", "test", "uat", "staging", "stage", "dev":
		return true
	}
	for _, prefix := range []string{
		"demo-", "sandbox-", "try-", "test-", "uat-", "staging-", "stage-", "dev-",
	} {
		if strings.HasPrefix(label, prefix) {
			return true
		}
	}
	return false
}

// CheckBlockedFixedRestOrigin returns a non-empty reason when a REST tool's
// x-origin host is unsafe to ship for the given app and host_selector status.
func CheckBlockedFixedRestOrigin(host, appID string, hasHostSelector bool) string {
	h := strings.ToLower(strings.TrimSuffix(strings.TrimSpace(host), "."))
	if h == "" || h == "localhost" || strings.HasSuffix(h, ".test") || strings.HasSuffix(h, ".invalid") || strings.HasSuffix(h, ".localhost") {
		return ""
	}
	for blocked, why := range knownFixedNonCustomerHosts {
		if matchesHostOrSubdomain(h, blocked) {
			return fmt.Sprintf("targets %s (%s) and cannot be shipped as a fixed origin", why, blocked)
		}
	}
	isPlaceholder := false
	labels := strings.Split(h, ".")
	// Exclude the TLD (final label) from non-production label checks so
	// legitimate .dev production domains (e.g. api.depot.dev) are allowed,
	// while subdomain/registrable labels like dev.example.com or demo.goharbor.io remain blocked.
	checkCount := len(labels)
	if checkCount >= 2 {
		checkCount--
	}
	for i, label := range labels {
		if i < checkCount && isNonProductionHostLabel(label) && !(label == "dev" && knownProductionDevHosts[h]) {
			return fmt.Sprintf("targets a non-production/demo/test host label %q and cannot be shipped as a fixed origin", label)
		}
		if strings.HasPrefix(label, "your-") {
			isPlaceholder = true
		}
	}
	if isPlaceholder && !hasHostSelector {
		return "is a placeholder host and requires a host_selector credential part"
	}
	if selfHostedAppIDs[strings.ToLower(strings.TrimSpace(appID))] && !hasHostSelector {
		return fmt.Sprintf("belongs to self-hosted app %q and requires a host_selector credential part so customer credentials are never sent to a fixed host", appID)
	}
	return ""
}

// checkRestDemoOrigins is the build-time admission gate for REST origins:
// no active REST provider may ship a public demo, sandbox, community, or vendor
// test/try/uat/staging/dev x-origin host; placeholder origins (your-*) and
// self-hosted apps carrying credentials are admitted only when the provider
// declares a customer host_selector credential part that overrides the origin
// at call time.
func checkRestDemoOrigins(p *Provider, tools []Tool) []error {
	if p.Kind != KindREST || p.Lifecycle.Status == "sunset" || p.Lifecycle.Status == StatusTest {
		return nil
	}
	hasHostSelector := false
	hasSecretCredential := false
	for _, cp := range p.Auth.CredentialParts {
		if cp.Kind == "host_selector" {
			hasHostSelector = true
		}
		if cp.Secret {
			hasSecretCredential = true
		}
	}
	var errs []error
	if strings.TrimSpace(p.HostKind) == "" {
		errs = append(errs, fmt.Errorf("%s: active REST provider %s/%s must declare hostKind (vendor_saas or self_hosted)", p.path, p.App, p.ID))
	}
	selfHostedApp := p.HostKind == "self_hosted" || selfHostedAppIDs[strings.ToLower(strings.TrimSpace(p.App))]
	if selfHostedApp && hasSecretCredential && !hasHostSelector {
		errs = append(errs, fmt.Errorf("%s: self-hosted REST provider %s/%s carries secret credentials without a host_selector credential part", p.path, p.App, p.ID))
	}
	if selfHostedApp {
		for _, cp := range p.Auth.CredentialParts {
			if cp.Kind == "host_selector" && cp.HostMatch != "self_hosted" {
				errs = append(errs, fmt.Errorf("%s: self-hosted REST provider %s/%s host_selector %s has hostMatch %q, want \"self_hosted\" so a customer's own instance is accepted", p.path, p.App, p.ID, cp.Name, cp.HostMatch))
			}
		}
	}
	for i, t := range tools {
		if len(t.InputSchema) == 0 {
			continue
		}
		var root struct {
			Origin string `json:"x-origin"`
		}
		if err := json.Unmarshal(t.InputSchema, &root); err != nil || strings.TrimSpace(root.Origin) == "" {
			continue
		}
		u, err := url.Parse(strings.TrimSpace(root.Origin))
		if err != nil {
			continue
		}
		host := strings.ToLower(strings.TrimSuffix(u.Hostname(), "."))
		if reason := CheckBlockedFixedRestOrigin(host, p.App, hasHostSelector); reason != "" {
			errs = append(errs, fmt.Errorf("%s: tool %s x-origin host %s %s", p.toolFile(i), t.Name, host, reason))
		}
	}
	return errs
}

// checkScopeUnion requires the scopes an oauth2 provider's tools need,
// together, to equal the scopes it requests, apart from protocol scopes.
func checkScopeUnion(p *Provider, tools []Tool) []error {
	var errs []error
	o := p.Auth.OAuth2
	if o == nil {
		for i, t := range tools {
			if t.Scopes != nil {
				errs = append(errs, fmt.Errorf("%s: tool %s lists scopes, but the provider does not use oauth2", p.toolFile(i), t.Name))
			}
		}
		return errs
	}
	if len(tools) == 0 {
		return nil // tools are discovered live; nothing to compare
	}
	needed := map[string]bool{}
	for i, t := range tools {
		if t.Scopes == nil {
			errs = append(errs, fmt.Errorf("%s: tool %s declares no scopes; an oauth2 provider's tools each list the scopes they need", p.toolFile(i), t.Name))
		}
		for _, s := range t.Scopes {
			needed[s] = true
			if !slices.Contains(o.Scopes, s) {
				errs = append(errs, fmt.Errorf("%s: tool %s needs %s, which auth.oauth2.scopes does not request", p.toolFile(i), t.Name, s))
			}
		}
	}
	for _, s := range o.Scopes {
		if !needed[s] && !slices.Contains(protocolScopes, s) {
			errs = append(errs, fmt.Errorf("%s: auth.oauth2.scopes requests %s, which no tool needs", p.path, s))
		}
	}
	return errs
}

// schemaDialect lists why a tool schema is not plain JSON Schema 2020-12:
// another declared dialect, a draft-07 keyword, items as an array, a remote
// reference, or an inputSchema whose root is not an object.
func schemaDialect(name string, doc json.RawMessage) []string {
	var root map[string]any
	if err := json.Unmarshal(doc, &root); err != nil {
		return []string{fmt.Sprintf("%s is not a JSON object", name)}
	}
	var out []string
	if d, ok := root["$schema"]; ok && d != draft2020 {
		out = append(out, fmt.Sprintf("%s declares %v; only %s is accepted", name, d, draft2020))
	}
	if name == "inputSchema" && root["type"] != "object" {
		out = append(out, "inputSchema's root must have type object")
	}
	walkSchema(root, func(keyword string, value any) {
		if why, legacy := legacyKeywords[keyword]; legacy {
			out = append(out, fmt.Sprintf("%s uses %s, which %s", name, keyword, why))
		}
		if _, isArray := value.([]any); isArray && keyword == "items" {
			out = append(out, fmt.Sprintf("%s uses items as an array, which JSON Schema 2020-12 replaced with prefixItems", name))
		}
		if ref, ok := value.(string); ok && keyword == "$ref" && !strings.HasPrefix(ref, "#") {
			out = append(out, fmt.Sprintf("%s references %s; only local references are allowed", name, ref))
		}
	})
	return out
}

// Keywords whose value is a subschema, a map of them, or a list of them.
var (
	subschemaKeywords = []string{"items", "additionalItems", "additionalProperties", "not", "if", "then", "else",
		"contains", "propertyNames", "unevaluatedItems", "unevaluatedProperties"}
	schemaMapKeywords  = []string{"properties", "patternProperties", "$defs", "definitions", "dependentSchemas", "dependencies"}
	schemaListKeywords = []string{"allOf", "anyOf", "oneOf", "prefixItems", "items"}
)

// walkSchema calls visit with each keyword of a schema object and of every
// subschema in it. Property names, enum values and defaults are data, not
// keywords, so they are never visited as keywords.
func walkSchema(schema map[string]any, visit func(keyword string, value any)) {
	for _, k := range sortedNames(schema) {
		v := schema[k]
		visit(k, v)
		switch {
		case slices.Contains(schemaMapKeywords, k):
			if m, ok := v.(map[string]any); ok {
				for _, name := range sortedNames(m) {
					if sub, ok := m[name].(map[string]any); ok {
						walkSchema(sub, visit)
					}
				}
			}
		case slices.Contains(subschemaKeywords, k) || slices.Contains(schemaListKeywords, k):
			switch x := v.(type) {
			case map[string]any:
				walkSchema(x, visit)
			case []any:
				for _, e := range x {
					if sub, ok := e.(map[string]any); ok {
						walkSchema(sub, visit)
					}
				}
			}
		}
	}
}

// mcpTool is a tool as tools/list sends it.
type mcpTool struct {
	Name         string          `json:"name"`
	Title        string          `json:"title,omitempty"`
	Description  string          `json:"description,omitempty"`
	InputSchema  json.RawMessage `json:"inputSchema"`
	OutputSchema json.RawMessage `json:"outputSchema,omitempty"`
	Annotations  Annotations     `json:"annotations"`
}

// ToolListTokens estimates the tokens of a tools/list carrying tools, as the
// gateway does: characters / 4, rounded up.
func ToolListTokens(tools []Tool) int {
	chars := 0
	for _, t := range tools {
		in := t.InputSchema
		if len(in) == 0 {
			in = json.RawMessage(`{"type":"object"}`)
		}
		data, _ := json.Marshal(mcpTool{t.Name, t.Title, t.Description, in, t.OutputSchema, t.Annotations})
		chars += len([]rune(string(data)))
	}
	return (chars + 3) / 4
}

// isGraphQLMutationTool is a rest tool that runs GraphQL mutations (its
// inputSchema root carries x-graphqlOperation: mutation). Any mutation may
// delete data, so the tool is destructive; denying it would make it unusable,
// so it is the one destructive tool that asks first.
func isGraphQLMutationTool(t Tool) bool {
	var root struct {
		Operation string `json:"x-graphqlOperation"`
	}
	return len(t.InputSchema) > 0 && json.Unmarshal(t.InputSchema, &root) == nil && root.Operation == "mutation"
}

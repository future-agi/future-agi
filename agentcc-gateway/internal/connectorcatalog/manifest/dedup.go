package manifest

import (
	"errors"
	"fmt"
	"net/url"
	"slices"
	"strings"
)

// Duplicate finding reasons reported by FindDuplicates and Deduplicate.
const (
	DuplicateReasonSharedMCPURL = "shared_mcp_url"
	DuplicateReasonMCPTwinSlug  = "mcp_twin_slug"
)

// DuplicateFinding reports a pair of active catalog apps representing the same
// product (either sharing a static vendor MCP URL or forming a <slug> / <slug>-mcp twin).
type DuplicateFinding struct {
	Reason       string `json:"reason"`
	CanonicalApp string `json:"canonicalApp"`
	DuplicateApp string `json:"duplicateApp"`
	SharedValue  string `json:"sharedValue"`
}

// SharedMCPURLAllowlist lists distinct products that legitimately share one
// vendor MCP endpoint, so FindDuplicates, CheckDuplicates and
// CheckSharedMCPURLs do not report them as twins: Microsoft Outlook and
// Microsoft Teams both use the WorkIQ server but are separate products.
// Pair keys are sorted alphabetically.
var SharedMCPURLAllowlist = map[[2]string]string{
	{"atlassian", "confluence"}:              "distinct Atlassian Confluence product sharing the official Rovo MCP endpoint",
	{"atlassian", "jira"}:                    "distinct Atlassian Jira product sharing the official Rovo MCP endpoint",
	{"confluence", "jira"}:                   "distinct Atlassian Jira and Confluence products sharing the official Rovo MCP endpoint",
	{"microsoft-outlook", "microsoft-teams"}: "distinct Microsoft 365 products sharing the WorkIQ MCP endpoint",
}

// SharedMCPURLPendingConsolidation lists "<app>-mcp" twins that still share
// a vendor MCP endpoint with their base app and wait to be consolidated into
// it (the twin sunset with replacedBy, its provider moved to the base app).
// CheckSharedMCPURLs tolerates these known pairs; FindDuplicates still
// reports them. Remove a pair once it is consolidated: the repository
// catalog test fails on an entry whose apps no longer share an endpoint.
// Pair keys are sorted alphabetically.
var SharedMCPURLPendingConsolidation = map[[2]string]string{
	{"expo", "expo-eas-mcp"}:               "https://mcp.expo.dev/mcp",
	{"hcp-terraform", "hcp-terraform-mcp"}: "https://mcp.terraform.io/mcp",
	{"honeybadger", "honeybadger-mcp"}:     "https://mcp.honeybadger.io/mcp",
	{"honeycomb", "honeycomb-mcp"}:         "https://mcp.honeycomb.io/mcp",
	{"jam-dev", "jam-dev-mcp"}:             "https://mcp.jam.dev/mcp",
	{"launchdarkly", "launchdarkly-mcp"}:   "https://mcp.launchdarkly.com/mcp",
	{"linear", "linear-remote-mcp"}:        "https://mcp.linear.app/mcp",
	{"new-relic", "new-relic-mcp"}:         "https://mcp.newrelic.com/mcp",
	{"ngrok", "ngrok-mcp"}:                 "https://mcp.ngrok.com/mcp",
	{"northflank", "northflank-mcp"}:       "https://mcp.northflank.com/mcp",
	{"prisma", "prisma-mcp"}:               "https://mcp.prisma.io/mcp",
	{"render", "render-mcp"}:               "https://mcp.render.com/mcp",
	{"rootly", "rootly-mcp"}:               "https://mcp.rootly.com/mcp",
	{"sentry", "sentry-mcp"}:               "https://mcp.sentry.dev/mcp",
	{"supabase", "supabase-mcp"}:           "https://mcp.supabase.com/mcp",
	{"trulioo", "trulioo-mcp"}:             "https://mcp.trulioo.com/mcp",
	{"upstash", "upstash-mcp"}:             "https://mcp.upstash.com/mcp",
	{"vercel", "vercel-mcp"}:               "https://mcp.vercel.com",
}

// sortedPair returns a and b as an alphabetically sorted pair key.
func sortedPair(a, b string) [2]string {
	if a > b {
		a, b = b, a
	}
	return [2]string{a, b}
}

// IsAllowedSharedMCPPair reports whether two distinct app IDs are explicitly
// allowlisted to share a vendor MCP endpoint.
func IsAllowedSharedMCPPair(a, b string) bool {
	_, ok := SharedMCPURLAllowlist[sortedPair(a, b)]
	return ok
}

// activeVendorMCPURLGroups maps each normalized static HTTP vendor_mcp
// transport.url to the active apps whose active providers use it, each app
// once per URL, in catalog order.
func activeVendorMCPURLGroups(cat *Catalog) map[string][]*App {
	urlToApps := map[string][]*App{}
	if cat == nil {
		return urlToApps
	}
	for _, app := range cat.Apps {
		if app.Lifecycle.Status == "sunset" || app.Lifecycle.Status == StatusTest {
			continue
		}
		seenForApp := map[string]bool{}
		for _, p := range app.Providers {
			if p.Lifecycle.Status == "sunset" || p.Lifecycle.Status == StatusTest || p.Kind != KindVendorMCP || p.Transport.Kind != "http" {
				continue
			}
			norm, ok := NormalizeMCPURL(p.Transport.URL)
			if !ok || seenForApp[norm] {
				continue
			}
			seenForApp[norm] = true
			urlToApps[norm] = append(urlToApps[norm], app)
		}
	}
	return urlToApps
}

// CheckSharedMCPURLs is the catalog lint for shared vendor MCP endpoints. It
// fails when two active apps use the same static vendor_mcp transport.url,
// unless the pair is in SharedMCPURLAllowlist (distinct products) or
// SharedMCPURLPendingConsolidation (known twins not yet consolidated). A
// product reachable with several auth methods is one app with several
// providers, not one app per auth method.
func CheckSharedMCPURLs(cat *Catalog) error {
	var errs []error
	for _, f := range FindDuplicates(cat) {
		if f.Reason != DuplicateReasonSharedMCPURL {
			continue
		}
		if _, pending := SharedMCPURLPendingConsolidation[sortedPair(f.CanonicalApp, f.DuplicateApp)]; pending {
			continue
		}
		errs = append(errs, fmt.Errorf("%s; if they are distinct products, add the pair to manifest.SharedMCPURLAllowlist", f))
	}
	return errors.Join(errs...)
}

// StaleSharedMCPURLEntries names each SharedMCPURLAllowlist and
// SharedMCPURLPendingConsolidation pair whose apps no longer share an active
// static vendor MCP endpoint in cat, sorted, so both lists only shrink as
// twins are consolidated.
func StaleSharedMCPURLEntries(cat *Catalog) []string {
	sharing := map[[2]string]bool{}
	for _, apps := range activeVendorMCPURLGroups(cat) {
		for i := range apps {
			for j := i + 1; j < len(apps); j++ {
				sharing[sortedPair(apps[i].ID, apps[j].ID)] = true
			}
		}
	}
	var stale []string
	for name, list := range map[string]map[[2]string]string{
		"SharedMCPURLAllowlist":            SharedMCPURLAllowlist,
		"SharedMCPURLPendingConsolidation": SharedMCPURLPendingConsolidation,
	} {
		for pair := range list {
			if !sharing[pair] {
				stale = append(stale, fmt.Sprintf("%s %s/%s", name, pair[0], pair[1]))
			}
		}
	}
	slices.Sort(stale)
	return stale
}

// ResolveAppAlias resolves an app ID in cat, following lifecycle.replacedBy
// pointers when an app has been sunset into a canonical replacement. Returns
// the resolved app (or nil if not found) and the chain of visited alias IDs.
func ResolveAppAlias(cat *Catalog, id string) (*App, []string) {
	if cat == nil || strings.TrimSpace(id) == "" {
		return nil, nil
	}
	cur := strings.TrimSpace(id)
	var chain []string
	seen := map[string]bool{}
	for {
		if seen[cur] {
			return cat.App(cur), chain
		}
		seen[cur] = true
		app := cat.App(cur)
		if app == nil {
			return nil, chain
		}
		if app.Lifecycle.Status == "sunset" && strings.TrimSpace(app.Lifecycle.ReplacedBy) != "" {
			next := strings.TrimSpace(app.Lifecycle.ReplacedBy)
			if cat.App(next) != nil {
				chain = append(chain, cur)
				cur = next
				continue
			}
		}
		return app, chain
	}
}

func (d DuplicateFinding) String() string {
	switch d.Reason {
	case DuplicateReasonSharedMCPURL:
		return fmt.Sprintf("duplicate apps %s and %s share vendor_mcp transport.url %s (merge providers under %s or sunset the duplicate with replacedBy)",
			d.CanonicalApp, d.DuplicateApp, d.SharedValue, d.CanonicalApp)
	default:
		return fmt.Sprintf("duplicate MCP twin app %s alongside %s sharing vendor domain %s (merge providers under %s or sunset %s with replacedBy)",
			d.DuplicateApp, d.CanonicalApp, d.SharedValue, d.CanonicalApp, d.DuplicateApp)
	}
}

// DedupMerge describes one duplicate app collapsed into a canonical app by Deduplicate.
type DedupMerge struct {
	CanonicalApp     string   `json:"canonicalApp"`
	AbsorbedApp      string   `json:"absorbedApp"`
	Reasons          []string `json:"reasons"`
	MergedProviders  []string `json:"mergedProviders,omitempty"`
	SkippedProviders []string `json:"skippedProviders,omitempty"`
}

// NormalizeMCPURL returns a canonical comparison form for a static HTTP(S)
// transport.url: lowercase scheme and host, default port stripped, trailing
// slash removed from non-root paths. Templated URLs containing '{' or '}'
// return ("", false).
func NormalizeMCPURL(raw string) (string, bool) {
	raw = strings.TrimSpace(raw)
	if raw == "" || strings.ContainsAny(raw, "{}") {
		return "", false
	}
	u, err := url.Parse(raw)
	if err != nil {
		return "", false
	}
	scheme := strings.ToLower(u.Scheme)
	if scheme != "http" && scheme != "https" {
		return "", false
	}
	host := strings.ToLower(strings.TrimSuffix(u.Hostname(), "."))
	if host == "" {
		return "", false
	}
	port := u.Port()
	if (scheme == "https" && port == "443") || (scheme == "http" && port == "80") {
		port = ""
	}
	if port != "" {
		host = host + ":" + port
	}
	path := u.EscapedPath()
	if len(path) > 1 {
		path = strings.TrimRight(path, "/")
	}
	if path == "/" {
		path = ""
	}
	out := scheme + "://" + host + path
	if u.RawQuery != "" {
		out += "?" + u.RawQuery
	}
	return out, true
}

// CanonicalBaseSlug strips a trailing "-remote-mcp" or "-mcp" suffix from an
// app ID, returning the base slug and true if a suffix was stripped.
func CanonicalBaseSlug(id string) (string, bool) {
	for _, suffix := range []string{"-remote-mcp", "-mcp"} {
		if base, ok := strings.CutSuffix(id, suffix); ok && len(base) >= 2 {
			return base, true
		}
	}
	return id, false
}

// FindDuplicates scans active (non-sunset) apps in cat for:
//  1. Two or more active apps sharing the same normalized static vendor_mcp URL.
//  2. Active "<slug>-mcp" / "<slug>-remote-mcp" twin apps alongside an active
//     "<slug>" app when they share at least one vendor domain.
func FindDuplicates(cat *Catalog) []DuplicateFinding {
	if cat == nil {
		return nil
	}
	activeByID := map[string]*App{}
	for _, app := range cat.Apps {
		if app.Lifecycle.Status == "sunset" || app.Lifecycle.Status == StatusTest {
			continue
		}
		activeByID[app.ID] = app
	}

	var findings []DuplicateFinding
	seenPairs := map[string]bool{}
	record := func(reason string, a, b *App, shared string) {
		canon, dup := a, b
		if compareCanonicalApp(b, a) < 0 {
			canon, dup = b, a
		}
		key := reason + "|" + canon.ID + "|" + dup.ID + "|" + shared
		if seenPairs[key] {
			return
		}
		seenPairs[key] = true
		findings = append(findings, DuplicateFinding{
			Reason:       reason,
			CanonicalApp: canon.ID,
			DuplicateApp: dup.ID,
			SharedValue:  shared,
		})
	}

	// Rule 1: Shared static HTTP vendor_mcp transport.url across distinct active apps.
	urlToApps := activeVendorMCPURLGroups(cat)
	urls := make([]string, 0, len(urlToApps))
	for u := range urlToApps {
		urls = append(urls, u)
	}
	slices.Sort(urls)
	for _, u := range urls {
		apps := urlToApps[u]
		if len(apps) < 2 {
			continue
		}
		slices.SortFunc(apps, compareCanonicalApp)
		canon := apps[0]
		for _, dup := range apps[1:] {
			if IsAllowedSharedMCPPair(canon.ID, dup.ID) {
				continue
			}
			record(DuplicateReasonSharedMCPURL, canon, dup, u)
		}
	}

	// Rule 2: Active "<base>-mcp" or "<base>-remote-mcp" twin alongside active "<base>"
	// sharing at least one vendor domain.
	for _, app := range cat.Apps {
		if app.Lifecycle.Status == "sunset" || app.Lifecycle.Status == StatusTest {
			continue
		}
		baseID, isTwin := CanonicalBaseSlug(app.ID)
		if !isTwin {
			continue
		}
		baseApp := activeByID[baseID]
		if baseApp == nil {
			continue
		}
		if domain, ok := sharedVendorDomain(baseApp, app); ok {
			record(DuplicateReasonMCPTwinSlug, baseApp, app, domain)
		}
	}

	slices.SortFunc(findings, func(a, b DuplicateFinding) int {
		if c := strings.Compare(a.CanonicalApp, b.CanonicalApp); c != 0 {
			return c
		}
		if c := strings.Compare(a.DuplicateApp, b.DuplicateApp); c != 0 {
			return c
		}
		if c := strings.Compare(a.Reason, b.Reason); c != 0 {
			return c
		}
		return strings.Compare(a.SharedValue, b.SharedValue)
	})
	return findings
}

// CheckDuplicates returns an error if cat has any active duplicate MCP/REST apps.
func CheckDuplicates(cat *Catalog) error {
	findings := FindDuplicates(cat)
	if len(findings) == 0 {
		return nil
	}
	errs := make([]error, len(findings))
	for i, f := range findings {
		errs[i] = errors.New(f.String())
	}
	return errors.Join(errs...)
}

// Deduplicate returns a deterministically deduplicated copy of cat where every
// cluster of duplicate apps (shared vendor MCP URL or -mcp/-remote-mcp twin on
// the same vendor domain) is merged into its single canonical app.
func Deduplicate(cat *Catalog) (*Catalog, []DedupMerge) {
	if cat == nil {
		return &Catalog{}, nil
	}
	findings := FindDuplicates(cat)
	if len(findings) == 0 {
		out := &Catalog{
			Apps:      make([]*App, len(cat.Apps)),
			Platforms: slices.Clone(cat.Platforms),
		}
		for i, a := range cat.Apps {
			cloned := cloneAppRecord(a)
			out.Apps[i] = cloned
		}
		return out, nil
	}

	// Union-Find over active duplicate pairs.
	parent := map[string]string{}
	var find func(string) string
	find = func(x string) string {
		if p, ok := parent[x]; ok && p != x {
			parent[x] = find(p)
			return parent[x]
		}
		parent[x] = x
		return x
	}
	union := func(a, b string) {
		ra, rb := find(a), find(b)
		if ra != rb {
			if ra < rb {
				parent[rb] = ra
			} else {
				parent[ra] = rb
			}
		}
	}

	pairReasons := map[string][]string{}
	for _, f := range findings {
		union(f.CanonicalApp, f.DuplicateApp)
		key := f.CanonicalApp + "|" + f.DuplicateApp
		if !slices.Contains(pairReasons[key], f.Reason) {
			pairReasons[key] = append(pairReasons[key], f.Reason)
		}
		rkey := f.DuplicateApp + "|" + f.CanonicalApp
		if !slices.Contains(pairReasons[rkey], f.Reason) {
			pairReasons[rkey] = append(pairReasons[rkey], f.Reason)
		}
	}

	clusters := map[string][]*App{}
	for _, app := range cat.Apps {
		if _, inDup := parent[app.ID]; inDup {
			root := find(app.ID)
			clusters[root] = append(clusters[root], app)
		}
	}

	absorbed := map[string]bool{}
	mergedApps := map[string]*App{}
	var merges []DedupMerge

	roots := make([]string, 0, len(clusters))
	for r := range clusters {
		roots = append(roots, r)
	}
	slices.Sort(roots)

	for _, root := range roots {
		members := clusters[root]
		slices.SortFunc(members, compareCanonicalApp)
		canon := cloneAppRecord(members[0])
		for _, dup := range members[1:] {
			absorbed[dup.ID] = true
			mergeRec := mergeAppInto(canon, dup, pairReasons[canon.ID+"|"+dup.ID])
			merges = append(merges, mergeRec)
		}
		slices.SortFunc(canon.Providers, func(a, b *Provider) int {
			return strings.Compare(a.ID, b.ID)
		})
		if canon.Provider(canon.DefaultProvider) == nil && len(canon.Providers) > 0 {
			canon.DefaultProvider = pickCanonicalDefaultProvider(canon.Providers)
		}
		mergedApps[canon.ID] = canon
	}

	out := &Catalog{
		Platforms: slices.Clone(cat.Platforms),
	}
	for _, app := range cat.Apps {
		if absorbed[app.ID] {
			continue
		}
		if merged, ok := mergedApps[app.ID]; ok {
			out.Apps = append(out.Apps, merged)
		} else {
			out.Apps = append(out.Apps, cloneAppRecord(app))
		}
	}
	slices.SortFunc(out.Apps, func(a, b *App) int {
		return strings.Compare(a.ID, b.ID)
	})
	slices.SortFunc(merges, func(a, b DedupMerge) int {
		if c := strings.Compare(a.CanonicalApp, b.CanonicalApp); c != 0 {
			return c
		}
		return strings.Compare(a.AbsorbedApp, b.AbsorbedApp)
	})
	return out, merges
}

func mergeAppInto(canon, dup *App, reasons []string) DedupMerge {
	if len(reasons) == 0 {
		reasons = []string{DuplicateReasonSharedMCPURL}
	}
	slices.Sort(reasons)
	rec := DedupMerge{
		CanonicalApp: canon.ID,
		AbsorbedApp:  dup.ID,
		Reasons:      reasons,
	}

	// Merge vendor domains, categories, tags, and icon fallback.
	canon.Vendor.Domains = unionStrings(canon.Vendor.Domains, dup.Vendor.Domains, 16)
	canon.Vendor.GitHubOrgs = unionStrings(canon.Vendor.GitHubOrgs, dup.Vendor.GitHubOrgs, 16)
	canon.Categories = unionStrings(canon.Categories, dup.Categories, 8)
	canon.Tags = unionStrings(canon.Tags, dup.Tags, 16)
	if canon.Icon == nil && dup.Icon != nil {
		ic := *dup.Icon
		canon.Icon = &ic
	}

	existingIDs := map[string]bool{}
	existingSigs := map[string]bool{}
	for _, p := range canon.Providers {
		existingIDs[p.ID] = true
		existingSigs[providerSignature(p)] = true
	}

	for _, p := range dup.Providers {
		sig := providerSignature(p)
		if existingSigs[sig] {
			rec.SkippedProviders = append(rec.SkippedProviders, p.ID)
			continue
		}
		cloned := *p
		cloned.App = canon.ID
		cloned.app = canon
		if existingIDs[cloned.ID] {
			cloned.ID = disambiguateProviderID(cloned.ID, cloned.Auth.Kind, existingIDs)
		}
		existingIDs[cloned.ID] = true
		existingSigs[sig] = true
		canon.Providers = append(canon.Providers, &cloned)
		rec.MergedProviders = append(rec.MergedProviders, cloned.ID)
	}
	slices.Sort(rec.MergedProviders)
	slices.Sort(rec.SkippedProviders)
	return rec
}

func providerSignature(p *Provider) string {
	normURL, _ := NormalizeMCPURL(p.Transport.URL)
	if normURL == "" {
		normURL = p.Transport.URL
	}
	return p.Kind + "|" + p.Auth.Kind + "|" + normURL
}

func disambiguateProviderID(baseID, authKind string, existing map[string]bool) string {
	suffix := strings.ReplaceAll(authKind, "_", "-")
	if suffix == "" {
		suffix = "alt"
	}
	candidate := trimProviderID(baseID, "-"+suffix)
	if !existing[candidate] {
		return candidate
	}
	for n := 2; n < 100; n++ {
		c := trimProviderID(baseID, fmt.Sprintf("-%d", n))
		if !existing[c] {
			return c
		}
	}
	return candidate
}

func trimProviderID(base, suffix string) string {
	const maxLen = 24 // schema providerId: ^[a-z][a-z0-9-]{1,23}$
	if len(base)+len(suffix) <= maxLen {
		return base + suffix
	}
	keep := maxLen - len(suffix)
	if keep < 1 {
		keep = 1
	}
	return strings.TrimRight(base[:keep], "-") + suffix
}

func cloneAppRecord(a *App) *App {
	cloned := *a
	cloned.Vendor.Domains = slices.Clone(a.Vendor.Domains)
	cloned.Vendor.GitHubOrgs = slices.Clone(a.Vendor.GitHubOrgs)
	cloned.Categories = slices.Clone(a.Categories)
	cloned.Tags = slices.Clone(a.Tags)
	cloned.Sources = slices.Clone(a.Sources)
	if a.Icon != nil {
		ic := *a.Icon
		cloned.Icon = &ic
	}
	cloned.Providers = make([]*Provider, len(a.Providers))
	for i, p := range a.Providers {
		cp := *p
		cp.app = &cloned
		cloned.Providers[i] = &cp
	}
	return &cloned
}

func unionStrings(a, b []string, limit int) []string {
	out := slices.Clone(a)
	seen := map[string]bool{}
	for _, s := range out {
		seen[s] = true
	}
	for _, s := range b {
		if !seen[s] {
			if limit > 0 && len(out) >= limit {
				break
			}
			seen[s] = true
			out = append(out, s)
		}
	}
	return out
}

func sharedVendorDomain(a, b *App) (string, bool) {
	set := map[string]bool{}
	for _, d := range a.Vendor.Domains {
		set[strings.ToLower(strings.TrimSuffix(d, "."))] = true
	}
	var shared []string
	for _, d := range b.Vendor.Domains {
		norm := strings.ToLower(strings.TrimSuffix(d, "."))
		if set[norm] {
			shared = append(shared, norm)
		}
	}
	if len(shared) == 0 {
		return "", false
	}
	slices.Sort(shared)
	return shared[0], true
}

// compareCanonicalApp orders candidate duplicate apps deterministically:
//  1. Non-"-mcp"/"-remote-mcp" base slug wins over MCP twin slug.
//  2. Higher best quality tier (optimized > verified > listed).
//  3. Has OAuth provider over non-OAuth.
//  4. More inline tools.
//  5. Lexicographically smaller app ID.
func compareCanonicalApp(a, b *App) int {
	_, aTwin := CanonicalBaseSlug(a.ID)
	_, bTwin := CanonicalBaseSlug(b.ID)
	if aTwin != bTwin {
		if !aTwin {
			return -1
		}
		return 1
	}
	if ta, tb := bestTierRank(a), bestTierRank(b); ta != tb {
		return ta - tb
	}
	if oa, ob := hasOAuthProvider(a), hasOAuthProvider(b); oa != ob {
		if oa {
			return -1
		}
		return 1
	}
	if na, nb := totalInlineTools(a), totalInlineTools(b); na != nb {
		return nb - na // more tools wins
	}
	return strings.Compare(a.ID, b.ID)
}

func bestTierRank(a *App) int {
	best := 2
	for _, p := range a.Providers {
		switch p.Quality.Tier {
		case "optimized":
			return 0
		case "verified":
			if best > 1 {
				best = 1
			}
		}
	}
	return best
}

func hasOAuthProvider(a *App) bool {
	for _, p := range a.Providers {
		if p.Auth.Kind == AuthOAuth2 || p.Auth.Kind == AuthMCPOAuth {
			return true
		}
	}
	return false
}

func totalInlineTools(a *App) int {
	n := 0
	for _, p := range a.Providers {
		n += len(p.AllTools())
	}
	return n
}

func pickCanonicalDefaultProvider(providers []*Provider) string {
	best := providers[0]
	for _, p := range providers[1:] {
		if providerDefaultRank(p) < providerDefaultRank(best) {
			best = p
		}
	}
	return best.ID
}

func providerDefaultRank(p *Provider) string {
	tier := "2"
	switch p.Quality.Tier {
	case "optimized":
		tier = "0"
	case "verified":
		tier = "1"
	}
	auth := "2"
	switch p.Auth.Kind {
	case AuthOAuth2, AuthMCPOAuth:
		auth = "0"
	case AuthManagedVendor, AuthNone:
		auth = "1"
	}
	return tier + ":" + auth + ":" + p.ID
}

package manifest

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/xml"
	"fmt"
	"io"
	"net/url"
	"slices"
	"strings"
	"unicode"
)

// englishDoubleWords are valid English consecutive repetitions that are not
// template-generation bugs (unlike "List Abacum abacum datasets").
var englishDoubleWords = map[string]bool{
	"that": true,
	"had":  true,
	"is":   true,
	"in":   true,
	"to":   true,
}

// handCuratedDocsSpecAllowlist lists the explicitly reviewed legacy active REST
// providers that do not publish a single public machine-readable OpenAPI URL
// (or carry a pinned GraphQL introspection fixture) and are therefore permitted
// to cite vendor HTML API documentation in upstream.spec.url.
//
// Do not add unreviewed or template REST connectors here: new active REST
// providers must point upstream.spec.url at a machine-readable specification
// rather than pairing a mirrored tools.yaml overlay with an HTML docs page.
var handCuratedDocsSpecAllowlist = map[string]bool{
	"auth0/futureagi-rest":        true,
	"azure-devops/futureagi-rest": true,
	"brave-search/futureagi-rest": true,
	"brave-search/managed":        true,
	"confluence/futureagi-rest":   true,
	"ghost-cms/futureagi-rest":    true,
	"jira/futureagi-rest":         true,
	"linkedin/futureagi-rest":     true, // LinkedIn publishes OIDC docs, not a machine-readable REST spec.
	"metabase/futureagi-rest":     true,
	"okta/futureagi-rest":         true,
	"serper/futureagi-rest":       true,
	"serper/managed":              true,
	"shopify/futureagi-rest":      true,
	"twilio/futureagi-rest":       true,
	"woocommerce/futureagi-rest":  true,
	"outreach/futureagi-rest":     true,
	"quickbooks/futureagi-rest":   true,
	"reddit/futureagi-rest":       true,
	"salesloft/futureagi-rest":    true,
	"zoho-crm/futureagi-rest":     true,
	"zoho-desk/futureagi-rest":    true,
}

// IsHandCuratedDocsSpecAllowed reports whether appID/providerID is one of the
// explicitly reviewed active REST providers permitted to cite a human-facing
// API docs URL in upstream.spec.url.
func IsHandCuratedDocsSpecAllowed(appID, providerID string) bool {
	return handCuratedDocsSpecAllowlist[appID+"/"+providerID]
}

// HasDisallowedHTMLDocsSpecURL reports whether raw is a human-facing HTML docs
// URL for a provider that is not on the explicit hand-curated docs allowlist.
func HasDisallowedHTMLDocsSpecURL(appID, providerID, raw string) bool {
	return IsLikelyHTMLDocsURL(raw) && !IsHandCuratedDocsSpecAllowed(appID, providerID)
}

var machineSpecSuffixes = []string{
	".json",
	".yaml",
	".yml",
	".json.gz",
	".yaml.gz",
	".yml.gz",
	".raml",
	".wadl",
	".wsdl",
	".graphql",
	".gql",
}

var htmlDocsSuffixes = []string{
	".html",
	".htm",
	".shtml",
	".xhtml",
	".php",
	".asp",
	".aspx",
	".jsp",
	".md",
	".mdx",
}

var htmlDocsPathSegments = map[string]bool{
	"docs":            true,
	"doc":             true,
	"documentation":   true,
	"guide":           true,
	"guides":          true,
	"reference":       true,
	"references":      true,
	"intro":           true,
	"introduction":    true,
	"getting-started": true,
	"get-started":     true,
	"playground":      true,
	"tutorial":        true,
	"tutorials":       true,
	"manual":          true,
	"wiki":            true,
	"help":            true,
	"learn":           true,
	"overview":        true,
	"dev":             true,
	"en-us":           true,
}

var machineSpecPathSegments = map[string]bool{
	"openapi":  true,
	"swagger":  true,
	"api-docs": true,
	"spec":     true,
	"schema":   true,
}

func hasAnySuffix(s string, suffixes []string) bool {
	for _, suf := range suffixes {
		if strings.HasSuffix(s, suf) {
			return true
		}
	}
	return false
}

func isLikelyDocsHost(host string) bool {
	return strings.HasPrefix(host, "docs.") ||
		strings.HasPrefix(host, "learn.") ||
		strings.HasSuffix(host, ".github.io") ||
		strings.HasSuffix(host, ".readthedocs.io") ||
		strings.HasSuffix(host, ".gitbook.io") ||
		strings.HasSuffix(host, ".readme.io")
}

// IsLikelyHTMLDocsURL reports whether raw looks like a human-facing docs root
// or HTML page rather than a machine-readable OpenAPI, Swagger, Postman, or
// Google Discovery specification document.
func IsLikelyHTMLDocsURL(raw string) bool {
	u, err := url.Parse(strings.TrimSpace(raw))
	if err != nil {
		return false
	}
	path := strings.ToLower(strings.TrimSpace(u.Path))
	if hasAnySuffix(path, machineSpecSuffixes) || strings.Contains(path, "$discovery") {
		return false
	}
	if hasAnySuffix(path, htmlDocsSuffixes) {
		return true
	}
	if (path == "" || path == "/") && u.RawQuery == "" {
		return true
	}
	hasMachineSpecSeg := false
	for _, seg := range strings.Split(path, "/") {
		if seg == "" {
			continue
		}
		if htmlDocsPathSegments[seg] {
			return true
		}
		if seg != "api-docs" && (strings.HasSuffix(seg, "-docs") ||
			strings.HasSuffix(seg, "-documentation") ||
			strings.HasSuffix(seg, "-guide") ||
			strings.HasSuffix(seg, "-guides") ||
			strings.HasSuffix(seg, "-reference")) {
			return true
		}
		if machineSpecPathSegments[seg] {
			hasMachineSpecSeg = true
		}
	}
	host := strings.ToLower(u.Hostname())
	if isLikelyDocsHost(host) && !hasMachineSpecSeg {
		return true
	}
	return false
}

// FindDoubledWord detects consecutive duplicate word tokens in s
// (case-insensitive, e.g. "List Abacum abacum datasets" -> "abacum").
func FindDoubledWord(s string) (string, bool) {
	// Check consecutive word tokens within the same clause (separated only by
	// whitespace or hyphens), so sentence/JSON punctuation such as
	// `{"type":"text","text":"Hello"}` or `date. date is` does not false-positive.
	var prev string
	var cur strings.Builder
	flush := func(resetPrev bool) (string, bool) {
		if cur.Len() > 0 {
			w := strings.ToLower(cur.String())
			cur.Reset()
			if len(w) >= 2 && w == prev && !englishDoubleWords[w] && !isAllDigits(w) {
				return w, true
			}
			prev = w
		}
		if resetPrev {
			prev = ""
		}
		return "", false
	}
	for _, r := range s {
		switch {
		case unicode.IsLetter(r) || unicode.IsDigit(r) || r == '_':
			cur.WriteRune(r)
		case unicode.IsSpace(r) || r == '-':
			if w, ok := flush(false); ok {
				return w, true
			}
		default:
			if w, ok := flush(true); ok {
				return w, true
			}
		}
	}
	return flush(false)
}

func isAllDigits(s string) bool {
	for _, r := range s {
		if !unicode.IsDigit(r) {
			return false
		}
	}
	return len(s) > 0
}

// checkRestSpecQuality enforces L1 spec & template-output hygiene on active
// REST providers:
//  1. upstream.spec.url must point to a machine-readable spec path, not a bare
//     docs site root or .html page.
//  2. When loaded from a source catalog directory, an active REST provider must
//     be backed by a tools.yaml overlay or a pinned spec under fixtures/spec/,
//     and any provider declaring tools.generated must carry a tools.yaml overlay
//     so its generated tool definitions can be regenerated from the pinned spec.
//  3. REST tool titles and descriptions must not contain template doubled words
//     (e.g. "List Abacum abacum datasets").
func checkRestSpecQuality(p *Provider, tools []Tool) []error {
	if p.Kind != KindREST || p.Lifecycle.Status == "sunset" || p.Lifecycle.Status == StatusTest {
		return nil
	}
	var errs []error
	if p.Upstream != nil && p.Upstream.Spec != nil {
		if HasDisallowedHTMLDocsSpecURL(p.App, p.ID, p.Upstream.Spec.URL) {
			if p.loadedFromDir && p.hasToolsOverlay && !p.hasSpecFixture {
				errs = append(errs, fmt.Errorf("%s: upstream.spec.url %s points to a site root or HTML docs page rather than a machine-readable %s specification (a mirrored tools.yaml overlay alone does not satisfy the spec requirement)",
					p.path, p.Upstream.Spec.URL, p.Upstream.Spec.Format))
			} else {
				errs = append(errs, fmt.Errorf("%s: upstream.spec.url %s points to a site root or HTML docs page rather than a machine-readable %s specification",
					p.path, p.Upstream.Spec.URL, p.Upstream.Spec.Format))
			}
		}
	}
	if p.loadedFromDir {
		if !p.hasToolsOverlay && !p.hasSpecFixture && !IsHandCuratedDocsSpecAllowed(p.App, p.ID) {
			errs = append(errs, fmt.Errorf("%s: active REST provider has no tools.yaml overlay or fixtures/spec/ spec fixture backing its upstream.spec",
				p.path))
		} else if p.Tools.Generated != "" && !p.hasToolsOverlay {
			errs = append(errs, fmt.Errorf("%s: active REST provider declares tools.generated (%s) without a tools.yaml overlay",
				p.path, p.Tools.Generated))
		}
	}
	for i, t := range tools {
		if word, ok := FindDoubledWord(t.Title); ok {
			errs = append(errs, fmt.Errorf("%s: tool %s title %q repeats the word %q", p.toolFile(i), t.Name, t.Title, word))
		}
		if word, ok := FindDoubledWord(t.Description); ok {
			errs = append(errs, fmt.Errorf("%s: tool %s description repeats the word %q", p.toolFile(i), t.Name, word))
		}
	}
	return errs
}

// AnalyzeSVGQuality inspects a valid SVG brand mark and reports whether it is
// a trivial single-primitive placeholder (e.g. a lone circle, rect, or cross).
func AnalyzeSVGQuality(svg string) (isPlaceholder bool, reason string) {
	dec := xml.NewDecoder(strings.NewReader(svg))
	dec.Strict = true
	var paths, polygons, simpleShapes int
	var maxPathLen int
	for {
		tok, err := dec.Token()
		if err == io.EOF {
			break
		}
		if err != nil {
			return true, "unparseable SVG"
		}
		se, ok := tok.(xml.StartElement)
		if !ok {
			continue
		}
		switch se.Name.Local {
		case "path":
			paths++
			for _, a := range se.Attr {
				if a.Name.Local == "d" && len(a.Value) > maxPathLen {
					maxPathLen = len(a.Value)
				}
			}
		case "polygon", "polyline":
			polygons++
		case "circle", "rect", "ellipse", "line":
			simpleShapes++
		}
	}
	totalShapes := paths + polygons + simpleShapes
	if totalShapes == 0 {
		return true, "contains no vector shapes"
	}
	if paths == 0 && polygons == 0 && simpleShapes <= 1 {
		return true, "single basic geometric primitive (likely placeholder)"
	}
	if totalShapes == 1 && paths == 1 && maxPathLen < 12 {
		return true, "trivial single-segment path (likely placeholder)"
	}
	return false, ""
}

// IconAudit summarizes brand logo coverage, placeholder marks, and shared suite marks.
type IconAudit struct {
	WithIcon            int        `json:"withIcon"`
	MissingIcon         int        `json:"missingIcon"`
	CoveragePct         float64    `json:"coveragePct"`
	PlaceholderApps     []string   `json:"placeholderApps,omitempty"`
	DuplicateIconGroups [][]string `json:"duplicateIconGroups,omitempty"`
}

// AppDepth records inline operation and trigger counts for an app.
type AppDepth struct {
	AppID        string `json:"appId"`
	BestTier     string `json:"bestTier"`
	InlineTools  int    `json:"inlineTools"`
	TriggerCount int    `json:"triggerCount"`
}

// DepthAudit summarizes operation depth and trigger coverage across active apps.
type DepthAudit struct {
	AppsWithInlineTools    int        `json:"appsWithInlineTools"`
	AppsWithoutInlineTools int        `json:"appsWithoutInlineTools"`
	ProvidersWithTriggers  int        `json:"providersWithTriggers"`
	TotalInlineTools       int        `json:"totalInlineTools"`
	TotalTriggers          int        `json:"totalTriggers"`
	ThinTopTierApps        []AppDepth `json:"thinTopTierApps,omitempty"`
}

// QualityReport aggregates catalog quality checks across duplicate apps, REST
// spec hygiene, brand logo coverage, and operation/trigger depth.
type QualityReport struct {
	AppsTotal       int                `json:"appsTotal"`
	ActiveApps      int                `json:"activeApps"`
	ProvidersTotal  int                `json:"providersTotal"`
	ActiveProviders int                `json:"activeProviders"`
	Duplicates      []DuplicateFinding `json:"duplicates,omitempty"`
	RestSpecIssues  []string           `json:"restSpecIssues,omitempty"`
	Icons           IconAudit          `json:"icons"`
	Depth           DepthAudit         `json:"depth"`
}

// AuditQuality evaluates a catalog across deduplication, REST spec quality,
// brand icon coverage/uniqueness, and operation/trigger depth.
func AuditQuality(cat *Catalog) QualityReport {
	var rep QualityReport
	if cat == nil {
		return rep
	}
	rep.AppsTotal = len(cat.Apps)
	rep.Duplicates = FindDuplicates(cat)

	iconGroups := map[string][]string{}
	for _, app := range cat.Apps {
		rep.ProvidersTotal += len(app.Providers)
		if app.Lifecycle.Status == "sunset" || app.Lifecycle.Status == StatusTest {
			continue
		}
		rep.ActiveApps++

		// Icon coverage & uniqueness audit.
		if app.Icon != nil && strings.TrimSpace(app.Icon.Light) != "" {
			rep.Icons.WithIcon++
			if placeholder, _ := AnalyzeSVGQuality(app.Icon.Light); placeholder {
				rep.Icons.PlaceholderApps = append(rep.Icons.PlaceholderApps, app.ID)
			}
			sum := sha256.Sum256([]byte(strings.TrimSpace(app.Icon.Light)))
			h := hex.EncodeToString(sum[:])
			iconGroups[h] = append(iconGroups[h], app.ID)
		} else {
			rep.Icons.MissingIcon++
		}

		appTools := 0
		appTriggers := 0
		bestTier := "listed"
		hasREST := false
		for _, p := range app.Providers {
			if p.Lifecycle.Status == "sunset" || p.Lifecycle.Status == StatusTest {
				continue
			}
			rep.ActiveProviders++
			tools := p.AllTools()
			appTools += len(tools)
			rep.Depth.TotalInlineTools += len(tools)
			if p.Triggers != nil && len(p.Triggers.Events) > 0 {
				rep.Depth.ProvidersWithTriggers++
				appTriggers += len(p.Triggers.Events)
				rep.Depth.TotalTriggers += len(p.Triggers.Events)
			}
			if p.Kind == KindREST {
				hasREST = true
				for _, err := range checkRestSpecQuality(p, tools) {
					rep.RestSpecIssues = append(rep.RestSpecIssues, err.Error())
				}
			}
			if tierOrder(p.Quality.Tier) < tierOrder(bestTier) {
				bestTier = p.Quality.Tier
			}
		}

		if appTools > 0 {
			rep.Depth.AppsWithInlineTools++
		} else {
			rep.Depth.AppsWithoutInlineTools++
		}
		if hasREST && (bestTier == "verified" || bestTier == "optimized") && (appTools < 15 || appTriggers == 0) {
			rep.Depth.ThinTopTierApps = append(rep.Depth.ThinTopTierApps, AppDepth{
				AppID:        app.ID,
				BestTier:     bestTier,
				InlineTools:  appTools,
				TriggerCount: appTriggers,
			})
		}
	}

	if rep.ActiveApps > 0 {
		rep.Icons.CoveragePct = float64(rep.Icons.WithIcon) * 100.0 / float64(rep.ActiveApps)
	}
	slices.Sort(rep.Icons.PlaceholderApps)
	slices.Sort(rep.RestSpecIssues)

	for _, apps := range iconGroups {
		if len(apps) > 1 {
			slices.Sort(apps)
			rep.Icons.DuplicateIconGroups = append(rep.Icons.DuplicateIconGroups, apps)
		}
	}
	slices.SortFunc(rep.Icons.DuplicateIconGroups, func(a, b []string) int {
		return strings.Compare(a[0], b[0])
	})
	return rep
}

func tierOrder(tier string) int {
	switch tier {
	case "optimized":
		return 0
	case "verified":
		return 1
	default:
		return 2
	}
}

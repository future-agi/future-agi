package toolrouter

import (
	"bytes"
	"compress/gzip"
	_ "embed"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"net/url"
	"regexp"
	"runtime"
	"strings"
	"sync"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
)

//go:embed catalog_data.json.gz
var embeddedCatalogGz []byte

// Bundle is the canonical verified Enterprise Connector & Tool Catalog payload.
type Bundle struct {
	Schema                  string           `json:"schema"`
	Version                 string           `json:"version"`
	ConnectorCount          int              `json:"connectorCount"`
	NativeApiConnectorCount int              `json:"nativeApiConnectorCount"`
	DualConnectorCount      int              `json:"dualConnectorCount"`
	McpRemoteConnectorCount int              `json:"mcpRemoteConnectorCount"`
	McpLocalConnectorCount  int              `json:"mcpLocalConnectorCount"`
	OfficialMcpBackedCount  int              `json:"officialMcpBackedCount"`
	ToolCount               int              `json:"toolCount"`
	VerticalCounts          map[string]int   `json:"verticalCounts"`
	AdapterCounts           map[string]int   `json:"adapterCounts"`
	Connectors              []ConnectorEntry `json:"connectors"`
}

// ConnectorEntry represents one catalog-listed enterprise connector.
type ConnectorEntry struct {
	Slug              string     `json:"slug"`
	Name              string     `json:"name"`
	Vertical          string     `json:"vertical"`
	VerticalLabel     string     `json:"verticalLabel"`
	Description       string     `json:"description"`
	DocsUrl           string     `json:"docsUrl"`
	AdapterKind       string     `json:"adapterKind"`
	ToolDiscovery     string     `json:"toolDiscovery"`
	BaseUrl           string     `json:"baseUrl"`
	McpEndpoint       string     `json:"mcpEndpoint,omitempty"`
	AuthScheme        string     `json:"authScheme"`
	Tools             []ToolSpec `json:"tools"`
	QualityTier       string     `json:"qualityTier,omitempty"`
	Verified          bool       `json:"verified"`
	RestRuntimeServed bool       `json:"restRuntimeServed"`
	EndpointStatus    string     `json:"endpointStatus,omitempty"`
}

// ConnectorSummary is a lightweight connector descriptor for paginated hub browsing.
type ConnectorSummary struct {
	Slug              string `json:"slug"`
	Name              string `json:"name"`
	Category          string `json:"category"`
	Vertical          string `json:"vertical"`
	VerticalLabel     string `json:"verticalLabel"`
	AuthType          string `json:"authType"`
	AuthScheme        string `json:"authScheme"`
	AdapterKind       string `json:"adapterKind"`
	ToolCount         int    `json:"toolCount"`
	Description       string `json:"description"`
	DocsUrl           string `json:"docsUrl"`
	QualityTier       string `json:"quality_tier"`
	Verified          bool   `json:"verified"`
	RestRuntimeServed bool   `json:"rest_runtime_served"`
	EndpointStatus    string `json:"endpoint_status"`
}

// ToolAnnotations captures MCP tool safety hints.
type ToolAnnotations struct {
	ReadOnlyHint    bool `json:"readOnlyHint"`
	DestructiveHint bool `json:"destructiveHint"`
	IdempotentHint  bool `json:"idempotentHint"`
	OpenWorldHint   bool `json:"openWorldHint"`
}

// ToolOperation holds the vendor-documented HTTP method and path.
type ToolOperation struct {
	Method string `json:"method"`
	Path   string `json:"path"`
}

// ToolSpec represents one verified native REST/GraphQL tool.
type ToolSpec struct {
	Name        string                 `json:"name"`
	Title       string                 `json:"title"`
	Description string                 `json:"description"`
	Annotations ToolAnnotations        `json:"annotations"`
	Posture     string                 `json:"posture"`
	Operation   ToolOperation          `json:"operation"`
	Protocol    string                 `json:"protocol,omitempty"`
	InputSchema map[string]interface{} `json:"inputSchema"`
}

// IndexedTool pairs a ToolSpec with its parent connector metadata.
type IndexedTool struct {
	FullName      string   `json:"full_name"`
	Connector     string   `json:"connector"`
	ConnectorName string   `json:"connector_name"`
	Vertical      string   `json:"vertical"`
	BaseUrl       string   `json:"base_url"`
	QualityTier   string   `json:"quality_tier"`
	Verified      bool     `json:"verified"`
	Tool          ToolSpec `json:"tool"`
	EstimatedTok  int      `json:"estimated_tokens"`

	slugNorm   string
	slugSpaced string
	nameNorm   string
	toolSpaced string
	docLen     int
}

type posting struct {
	docIdx int32
	tf     float32
}

// SearchRequest configures a BM25-IDF dynamic tool routing query.
type SearchRequest struct {
	Query             string   `json:"query"`
	TopK              int      `json:"top_k,omitempty"`
	Vertical          string   `json:"vertical,omitempty"`
	ReadOnlyOnly      bool     `json:"read_only,omitempty"`
	AllowedConnectors []string `json:"connectors,omitempty"`
}

// SearchHit is one BM25-IDF ranked tool match.
type SearchHit struct {
	FullName      string   `json:"full_name"`
	Connector     string   `json:"connector"`
	ConnectorName string   `json:"connector_name"`
	Vertical      string   `json:"vertical"`
	QualityTier   string   `json:"quality_tier"`
	Verified      bool     `json:"verified"`
	Score         float64  `json:"score"`
	BaseUrl       string   `json:"base_url"`
	Tool          ToolSpec `json:"tool"`
}

// SearchResponse summarizes BM25-IDF search results and token compression.
type SearchResponse struct {
	Query                     string      `json:"query"`
	CatalogVersion            string      `json:"catalog_version"`
	TotalToolsIndexed         int         `json:"total_tools_indexed"`
	VerifiedConnectorCount    int         `json:"verified_connector_count"`
	ListedConnectorCount      int         `json:"listed_connector_count"`
	UnservedRestExcludedCount int         `json:"unserved_rest_excluded_count"`
	FullCatalogTokens         int         `json:"full_catalog_tokens"`
	RoutedTokens              int         `json:"routed_tokens"`
	TokenReductionPct         float64     `json:"token_reduction_pct"`
	Results                   []SearchHit `json:"results"`
}

// ExecuteRequest specifies a tool invocation or dry-run compilation.
type ExecuteRequest struct {
	Tool      string                 `json:"tool"`
	Arguments map[string]interface{} `json:"arguments,omitempty"`
	Approved  bool                   `json:"approved,omitempty"`
	DryRun    *bool                  `json:"dry_run,omitempty"`
}

// CompiledRequest represents the validated outbound vendor HTTP request.
type CompiledRequest struct {
	Method string `json:"method"`
	URL    string `json:"url"`
}

// ExecuteResponse is the structured outcome of POST /v1/tools/execute.
type ExecuteResponse struct {
	OK        bool             `json:"ok"`
	Tool      string           `json:"tool"`
	Connector string           `json:"connector,omitempty"`
	Posture   string           `json:"posture,omitempty"`
	DryRun    bool             `json:"dry_run"`
	Code      string           `json:"code,omitempty"`
	Error     string           `json:"error,omitempty"`
	Request   *CompiledRequest `json:"request,omitempty"`
}

// Catalog provides O(1) lookup, inverted-index BM25-IDF search, and safe request compilation.
type Catalog struct {
	Bundle                    Bundle
	VerifiedConnectorCount    int
	ListedConnectorCount      int
	UnservedRestExcludedCount int
	connectorsBySlug          map[string]*ConnectorEntry
	toolsByFullName           map[string]*IndexedTool
	tools                     []*IndexedTool
	postings                  map[string][]posting
	idf                       map[string]float32
	docNorm                   []float32
	avgDocLen                 float64
	fullCatalogTokens         int
	scorePool                 sync.Pool
}

const (
	bm25K1 = float32(1.5)
	bm25B  = float32(0.75)
)

var (
	defaultOnce    sync.Once
	defaultCatalog *Catalog
	defaultErr     error

	pathParamRe = regexp.MustCompile(`\{([A-Za-z0-9_.\-]+)\}`)
	stopWords   = map[string]bool{
		"a": true, "an": true, "and": true, "are": true, "as": true, "at": true,
		"be": true, "by": true, "for": true, "from": true, "in": true, "is": true,
		"it": true, "of": true, "on": true, "or": true, "that": true, "the": true,
		"this": true, "to": true, "via": true, "with": true, "my": true, "our": true,
		"your": true, "please": true, "can": true, "you": true,
	}
)

// Default returns the lazily loaded singleton Catalog from embedded gzip data.
func Default() (*Catalog, error) {
	defaultOnce.Do(func() {
		defaultCatalog, defaultErr = LoadFromGzip(embeddedCatalogGz)
	})
	return defaultCatalog, defaultErr
}

// estimateSchemaBytes approximates JSON-serialized length of a schema map
// without allocating a JSON byte buffer per tool.
func estimateSchemaBytes(v interface{}) int {
	switch x := v.(type) {
	case nil:
		return 4
	case string:
		return len(x) + 2
	case bool:
		return 5
	case float64, int, int64:
		return 6
	case []interface{}:
		n := 2
		for _, item := range x {
			n += estimateSchemaBytes(item) + 1
		}
		return n
	case map[string]interface{}:
		n := 2
		for k, val := range x {
			n += len(k) + 4 + estimateSchemaBytes(val)
		}
		return n
	default:
		return 8
	}
}

type catalogTruth struct {
	tier            string
	verified        bool
	hasRestRuntime  bool
	hasHostSelector bool
}

func tierRank(tier string) int {
	switch tier {
	case "optimized":
		return 3
	case "verified":
		return 2
	case "official":
		return 1
	default:
		return 0
	}
}

var (
	embeddedTruthOnce sync.Once
	embeddedTruthMap  map[string]catalogTruth
)

type embeddedProviderTruth struct {
	App       string `json:"app"`
	Kind      string `json:"kind"`
	Lifecycle struct {
		Status string `json:"status"`
	} `json:"lifecycle"`
	Quality struct {
		Tier string `json:"tier"`
	} `json:"quality"`
	Auth struct {
		Kind            string `json:"kind"`
		CredentialParts []struct {
			Kind string `json:"kind"`
		} `json:"credentialParts"`
	} `json:"auth"`
}

type embeddedProviderWithTools struct {
	embeddedProviderTruth
	Tools struct {
		Items []struct {
			InputSchema struct {
				Origin string `json:"x-origin"`
			} `json:"inputSchema"`
		} `json:"items"`
	} `json:"tools"`
}

var originFieldMarker = []byte(`"x-origin"`)

func loadEmbeddedCatalogTruth() map[string]catalogTruth {
	embeddedTruthOnce.Do(func() {
		var raw struct {
			Apps []struct {
				ID string `json:"id"`
			} `json:"apps"`
			Providers []json.RawMessage `json:"providers"`
		}
		if err := json.Unmarshal(connectors.BundleJSON, &raw); err != nil || len(raw.Apps) == 0 {
			return
		}
		type parsedProv struct {
			app             string
			tier            string
			hasHostSelector bool
			hasRestRuntime  bool
		}
		parsed := make([]parsedProv, len(raw.Providers))
		workers := runtime.GOMAXPROCS(0)
		if workers > 8 {
			workers = 8
		}
		if workers < 1 {
			workers = 1
		}
		if len(raw.Providers) < workers {
			workers = len(raw.Providers)
		}
		var wg sync.WaitGroup
		if workers > 0 {
			chunk := (len(raw.Providers) + workers - 1) / workers
			for w := 0; w < workers; w++ {
				start := w * chunk
				if start >= len(raw.Providers) {
					break
				}
				end := start + chunk
				if end > len(raw.Providers) {
					end = len(raw.Providers)
				}
				wg.Add(1)
				go func(lo, hi int) {
					defer wg.Done()
					for i := lo; i < hi; i++ {
						blob := raw.Providers[i]
						var base embeddedProviderTruth
						originClean := true
						if bytes.Contains(blob, originFieldMarker) {
							var full embeddedProviderWithTools
							if err := json.Unmarshal(blob, &full); err != nil || full.App == "" {
								continue
							}
							base = full.embeddedProviderTruth
							provHasHostSelector := false
							for _, part := range base.Auth.CredentialParts {
								if part.Kind == "host_selector" {
									provHasHostSelector = true
									break
								}
							}
							if !provHasHostSelector {
								for _, item := range full.Tools.Items {
									if item.InputSchema.Origin != "" && isDemoOrPlaceholderHost(item.InputSchema.Origin) {
										originClean = false
										break
									}
								}
							}
						} else {
							if err := json.Unmarshal(blob, &base); err != nil || base.App == "" {
								continue
							}
						}
						tier := base.Quality.Tier
						if tier == "" {
							tier = "listed"
						}
						provHasHostSelector := false
						for _, part := range base.Auth.CredentialParts {
							if part.Kind == "host_selector" {
								provHasHostSelector = true
								break
							}
						}
						hasRest := false
						if base.Kind == "rest" && base.Lifecycle.Status != "sunset" {
							authServed := base.Auth.Kind == "api_key" || base.Auth.Kind == "oauth2" || base.Auth.Kind == "managed_vendor" || base.Auth.Kind == "none"
							if authServed && originClean {
								hasRest = true
							}
						}
						parsed[i] = parsedProv{
							app:             base.App,
							tier:            tier,
							hasHostSelector: provHasHostSelector,
							hasRestRuntime:  hasRest,
						}
					}
				}(start, end)
			}
			wg.Wait()
		}
		out := make(map[string]catalogTruth, len(raw.Apps))
		for _, a := range raw.Apps {
			if a.ID != "" {
				out[a.ID] = catalogTruth{tier: "listed"}
			}
		}
		for _, p := range parsed {
			if p.app == "" {
				continue
			}
			truth, ok := out[p.app]
			if !ok {
				truth = catalogTruth{tier: "listed"}
			}
			if tierRank(p.tier) > tierRank(truth.tier) {
				truth.tier = p.tier
			}
			if p.hasHostSelector {
				truth.hasHostSelector = true
			}
			if p.hasRestRuntime {
				truth.hasRestRuntime = true
			}
			truth.verified = truth.tier == "verified" || truth.tier == "optimized"
			out[p.app] = truth
		}
		embeddedTruthMap = out
	})
	return embeddedTruthMap
}

func isDemoOrPlaceholderHost(rawURL string) bool {
	u, err := url.Parse(strings.TrimSpace(rawURL))
	if err != nil || u.Hostname() == "" {
		return false
	}
	host := strings.ToLower(strings.TrimSuffix(u.Hostname(), "."))
	if host == "moodledemo.net" || strings.HasSuffix(host, ".moodledemo.net") {
		return true
	}
	switch host {
	case "ci.jenkins.io", "meta.discourse.org", "dev.coder.com",
		"registry.goharbor.io", "try.access.worldpay.com", "codeberg.org":
		return true
	}
	for _, label := range strings.Split(host, ".") {
		if label == "demo" || label == "sandbox" || label == "example" ||
			strings.HasPrefix(label, "demo-") ||
			strings.HasPrefix(label, "sandbox-") ||
			strings.HasPrefix(label, "your-") {
			return true
		}
	}
	return false
}

// LoadFromGzip decompresses and builds an inverted BM25-IDF index over a canonical catalog bundle,
// cross-checked against the embedded connector catalog for truthful verification tiers and
// REST runtime availability.
func LoadFromGzip(gzBytes []byte) (*Catalog, error) {
	truthCh := make(chan map[string]catalogTruth, 1)
	go func() {
		truthCh <- loadEmbeddedCatalogTruth()
	}()

	zr, err := gzip.NewReader(bytes.NewReader(gzBytes))
	if err != nil {
		<-truthCh
		return nil, fmt.Errorf("open tool catalog gzip: %w", err)
	}
	defer zr.Close()

	rawJSON, err := io.ReadAll(zr)
	if err != nil {
		<-truthCh
		return nil, fmt.Errorf("read tool catalog gzip: %w", err)
	}

	var rawBundle struct {
		Schema                  string            `json:"schema"`
		Version                 string            `json:"version"`
		ConnectorCount          int               `json:"connectorCount"`
		NativeApiConnectorCount int               `json:"nativeApiConnectorCount"`
		DualConnectorCount      int               `json:"dualConnectorCount"`
		McpRemoteConnectorCount int               `json:"mcpRemoteConnectorCount"`
		McpLocalConnectorCount  int               `json:"mcpLocalConnectorCount"`
		OfficialMcpBackedCount  int               `json:"officialMcpBackedCount"`
		ToolCount               int               `json:"toolCount"`
		VerticalCounts          map[string]int    `json:"verticalCounts"`
		AdapterCounts           map[string]int    `json:"adapterCounts"`
		Connectors              []json.RawMessage `json:"connectors"`
	}
	if err := json.Unmarshal(rawJSON, &rawBundle); err != nil {
		<-truthCh
		return nil, fmt.Errorf("decode tool catalog json: %w", err)
	}

	bundle := Bundle{
		Schema:                  rawBundle.Schema,
		Version:                 rawBundle.Version,
		ConnectorCount:          rawBundle.ConnectorCount,
		NativeApiConnectorCount: rawBundle.NativeApiConnectorCount,
		DualConnectorCount:      rawBundle.DualConnectorCount,
		McpRemoteConnectorCount: rawBundle.McpRemoteConnectorCount,
		McpLocalConnectorCount:  rawBundle.McpLocalConnectorCount,
		OfficialMcpBackedCount:  rawBundle.OfficialMcpBackedCount,
		ToolCount:               rawBundle.ToolCount,
		VerticalCounts:          rawBundle.VerticalCounts,
		AdapterCounts:           rawBundle.AdapterCounts,
		Connectors:              make([]ConnectorEntry, len(rawBundle.Connectors)),
	}
	if n := len(rawBundle.Connectors); n > 0 {
		workers := runtime.GOMAXPROCS(0)
		if workers > 8 {
			workers = 8
		}
		if workers < 1 {
			workers = 1
		}
		if n < workers {
			workers = n
		}
		chunk := (n + workers - 1) / workers
		var (
			wg       sync.WaitGroup
			firstErr error
			errMu    sync.Mutex
		)
		for w := 0; w < workers; w++ {
			start := w * chunk
			if start >= n {
				break
			}
			end := start + chunk
			if end > n {
				end = n
			}
			wg.Add(1)
			go func(lo, hi int) {
				defer wg.Done()
				for i := lo; i < hi; i++ {
					if uErr := json.Unmarshal(rawBundle.Connectors[i], &bundle.Connectors[i]); uErr != nil {
						errMu.Lock()
						if firstErr == nil {
							firstErr = uErr
						}
						errMu.Unlock()
						return
					}
				}
			}(start, end)
		}
		wg.Wait()
		if firstErr != nil {
			<-truthCh
			return nil, fmt.Errorf("decode tool catalog json: %w", firstErr)
		}
	}

	truthBySlug := <-truthCh

	toolCap := bundle.ToolCount
	if toolCap < 64 {
		toolCap = 64
	}
	c := &Catalog{
		Bundle:           bundle,
		connectorsBySlug: make(map[string]*ConnectorEntry, len(bundle.Connectors)),
		toolsByFullName:  make(map[string]*IndexedTool, toolCap),
		tools:            make([]*IndexedTool, 0, toolCap),
		postings:         make(map[string][]posting, 24576),
		idf:              make(map[string]float32, 24576),
	}

	totalDocLen := 0
	weights := make(map[string]float32, 48)
	tokBuf := make([]string, 0, 64)

	for i := range c.Bundle.Connectors {
		conn := &c.Bundle.Connectors[i]
		truth, hasCatalog := truthBySlug[conn.Slug]
		if !hasCatalog {
			truth = catalogTruth{tier: "listed", verified: false, hasRestRuntime: false}
		}
		conn.QualityTier = truth.tier
		conn.Verified = truth.verified
		if conn.Verified {
			c.VerifiedConnectorCount++
		} else {
			c.ListedConnectorCount++
		}

		// Exclude REST tools for apps that have no served REST provider in the
		// catalog (and fail closed if embedded catalog truth failed to load,
		// OME-1433).
		if len(conn.Tools) > 0 && (truthBySlug == nil || !truth.hasRestRuntime) {
			c.UnservedRestExcludedCount++
			conn.Tools = nil
			conn.RestRuntimeServed = false
			if conn.McpEndpoint != "" || conn.AdapterKind == "dual-rest-mcp" {
				conn.AdapterKind = "mcp-remote"
			}
			conn.EndpointStatus = "mcp_only"
			c.connectorsBySlug[conn.Slug] = conn
			continue
		}

		if len(conn.Tools) > 0 && !truth.hasHostSelector && isDemoOrPlaceholderHost(conn.BaseUrl) {
			conn.RestRuntimeServed = false
			conn.EndpointStatus = "placeholder_or_demo"
			conn.Tools = nil
			c.connectorsBySlug[conn.Slug] = conn
			continue
		}

		conn.RestRuntimeServed = len(conn.Tools) > 0
		if conn.EndpointStatus == "" {
			conn.EndpointStatus = "reachable"
		}
		c.connectorsBySlug[conn.Slug] = conn
		if len(conn.Tools) == 0 {
			continue
		}

		slugNorm := strings.ToLower(conn.Slug)
		slugSpaced := strings.ReplaceAll(slugNorm, "-", " ")
		nameNorm := strings.ToLower(conn.Name)
		connText := conn.Slug + " " + conn.Name
		vertText := conn.Vertical + " " + conn.VerticalLabel

		for _, t := range conn.Tools {
			docIdx := int32(len(c.tools))
			fullName := conn.Slug + "__" + t.Name
			estTok := (len(fullName) + len(t.Title) + len(t.Description) + estimateSchemaBytes(t.InputSchema)) / 4
			if estTok < 32 {
				estTok = 32
			}

			clear(weights)
			tokBuf = addTokensFast(weights, tokBuf[:0], connText, 3.0)
			tokBuf = addTokensFast(weights, tokBuf[:0], t.Name, 3.4)
			tokBuf = addTokensFast(weights, tokBuf[:0], t.Title, 2.2)
			tokBuf = addTokensFast(weights, tokBuf[:0], vertText, 1.4)
			tokBuf = addTokensFast(weights, tokBuf[:0], t.Description, 1.2)
			if props, ok := t.InputSchema["properties"].(map[string]interface{}); ok {
				for k := range props {
					tokBuf = addTokensFast(weights, tokBuf[:0], k, 0.9)
				}
			}

			docLen := len(weights)
			if docLen == 0 {
				docLen = 1
			}
			for tok, tf := range weights {
				c.postings[tok] = append(c.postings[tok], posting{docIdx: docIdx, tf: tf})
			}
			totalDocLen += docLen
			c.fullCatalogTokens += estTok

			it := &IndexedTool{
				FullName:      fullName,
				Connector:     conn.Slug,
				ConnectorName: conn.Name,
				Vertical:      conn.Vertical,
				BaseUrl:       conn.BaseUrl,
				QualityTier:   conn.QualityTier,
				Verified:      conn.Verified,
				Tool:          t,
				EstimatedTok:  estTok,
				slugNorm:      slugNorm,
				slugSpaced:    slugSpaced,
				nameNorm:      nameNorm,
				toolSpaced:    strings.ToLower(strings.ReplaceAll(t.Name, "_", " ")),
				docLen:        docLen,
			}
			c.toolsByFullName[fullName] = it
			c.tools = append(c.tools, it)
		}
	}
	c.Bundle.ToolCount = len(c.tools)

	nDocs := len(c.tools)
	c.docNorm = make([]float32, nDocs)
	if nDocs > 0 {
		avgDL := float64(totalDocLen) / float64(nDocs)
		if avgDL < 1.0 {
			avgDL = 1.0
		}
		c.avgDocLen = avgDL
		for i, it := range c.tools {
			c.docNorm[i] = bm25K1 * (1.0 - bm25B + bm25B*(float32(it.docLen)/float32(avgDL)))
		}
		nDocsF := float64(nDocs)
		for tok, plist := range c.postings {
			df := float64(len(plist))
			c.idf[tok] = float32(math.Log(1.0 + (nDocsF-df+0.5)/(df+0.5)))
		}
	}

	c.scorePool.New = func() interface{} {
		buf := make([]float32, nDocs)
		return &buf
	}
	return c, nil
}

// appendTokens splits text on non-alphanumeric ASCII boundaries, lowercases,
// strips stopwords, and adds a lightweight singular form for plural nouns.
func appendTokens(dst []string, text string) []string {
	n := len(text)
	i := 0
	var scratch [64]byte
	for i < n {
		for i < n && !isAlnumASCII(text[i]) {
			i++
		}
		start := i
		k := 0
		for i < n && isAlnumASCII(text[i]) {
			ch := text[i]
			if ch >= 'A' && ch <= 'Z' {
				ch += 'a' - 'A'
			}
			if k < len(scratch) {
				scratch[k] = ch
			}
			k++
			i++
		}
		tokLen := i - start
		if tokLen <= 1 {
			continue
		}
		var tok string
		if tokLen <= len(scratch) {
			tok = string(scratch[:tokLen])
		} else {
			tok = strings.ToLower(text[start:i])
		}
		if stopWords[tok] {
			continue
		}
		dst = append(dst, tok)
		if tokLen > 4 && tok[tokLen-1] == 's' && tok[tokLen-2] != 's' {
			dst = append(dst, tok[:tokLen-1])
		}
	}
	return dst
}

func isAlnumASCII(b byte) bool {
	return (b >= 'a' && b <= 'z') || (b >= 'A' && b <= 'Z') || (b >= '0' && b <= '9')
}

func tokenize(text string) []string {
	return appendTokens(make([]string, 0, 16), text)
}

func addTokensFast(weights map[string]float32, buf []string, text string, weight float32) []string {
	buf = appendTokens(buf, text)
	for _, tok := range buf {
		weights[tok] += weight
	}
	return buf
}

// GetTool resolves a tool by canonical "slug__tool" or "slug.tool" name.
func (c *Catalog) GetTool(fullName string) (*IndexedTool, bool) {
	normalized := strings.ReplaceAll(strings.TrimSpace(fullName), ".", "__")
	t, ok := c.toolsByFullName[normalized]
	return t, ok
}

// ListTools returns a paginated slice of indexed tools filtered by connector/vertical/readOnly.
func (c *Catalog) ListTools(connector, vertical string, readOnlyOnly bool, offset, limit int) ([]*IndexedTool, int) {
	if limit <= 0 {
		limit = 50
	}
	if limit > 500 {
		limit = 500
	}
	if offset < 0 {
		offset = 0
	}
	filtered := make([]*IndexedTool, 0, min(len(c.tools), 256))
	for _, it := range c.tools {
		if connector != "" && it.Connector != connector {
			continue
		}
		if vertical != "" && it.Vertical != vertical {
			continue
		}
		if readOnlyOnly && !it.Tool.Annotations.ReadOnlyHint {
			continue
		}
		filtered = append(filtered, it)
	}
	total := len(filtered)
	if offset >= total {
		return nil, total
	}
	end := offset + limit
	if end > total {
		end = total
	}
	return filtered[offset:end], total
}

// ListConnectors returns a paginated slice of lightweight connector summaries for hub UIs.
func (c *Catalog) ListConnectors(vertical, authScheme, query string, offset, limit int) ([]ConnectorSummary, int) {
	if limit <= 0 {
		limit = 60
	}
	if limit > 500 {
		limit = 500
	}
	if offset < 0 {
		offset = 0
	}
	q := strings.ToLower(strings.TrimSpace(query))
	matched := make([]ConnectorSummary, 0, min(len(c.Bundle.Connectors), 128))
	for i := range c.Bundle.Connectors {
		conn := &c.Bundle.Connectors[i]
		if vertical != "" && conn.Vertical != vertical {
			continue
		}
		if authScheme != "" && conn.AuthScheme != authScheme {
			continue
		}
		if q != "" {
			if !strings.Contains(strings.ToLower(conn.Slug), q) &&
				!strings.Contains(strings.ToLower(conn.Name), q) &&
				!strings.Contains(strings.ToLower(conn.VerticalLabel), q) &&
				!strings.Contains(strings.ToLower(conn.Description), q) {
				continue
			}
		}
		authLabel := "API key"
		switch conn.AuthScheme {
		case "oauth2":
			authLabel = "OAuth 2.0"
		case "bearer":
			authLabel = "Bearer token"
		case "basic":
			authLabel = "Basic auth"
		case "none":
			authLabel = "No auth"
		}
		matched = append(matched, ConnectorSummary{
			Slug:              conn.Slug,
			Name:              conn.Name,
			Category:          conn.VerticalLabel,
			Vertical:          conn.Vertical,
			VerticalLabel:     conn.VerticalLabel,
			AuthType:          authLabel,
			AuthScheme:        conn.AuthScheme,
			AdapterKind:       conn.AdapterKind,
			ToolCount:         len(conn.Tools),
			Description:       conn.Description,
			DocsUrl:           conn.DocsUrl,
			QualityTier:       conn.QualityTier,
			Verified:          conn.Verified,
			RestRuntimeServed: conn.RestRuntimeServed,
			EndpointStatus:    conn.EndpointStatus,
		})
	}
	total := len(matched)
	if offset >= total {
		return nil, total
	}
	end := offset + limit
	if end > total {
		end = total
	}
	return matched[offset:end], total
}

// SearchTools ranks tools across the entire catalog using an inverted BM25-IDF index.
func (c *Catalog) SearchTools(req SearchRequest) SearchResponse {
	topK := req.TopK
	if topK <= 0 {
		topK = 8
	}
	if topK > 50 {
		topK = 50
	}

	rawTokens := tokenize(req.Query)
	qTokens := make([]string, 0, len(rawTokens))
	qTokenSet := make(map[string]bool, len(rawTokens))
	for _, qt := range rawTokens {
		if !qTokenSet[qt] {
			qTokenSet[qt] = true
			qTokens = append(qTokens, qt)
		}
	}

	var allow map[string]bool
	if len(req.AllowedConnectors) > 0 {
		allow = make(map[string]bool, len(req.AllowedConnectors))
		for _, slug := range req.AllowedConnectors {
			if s := strings.TrimSpace(slug); s != "" {
				allow[s] = true
			}
		}
	}

	scorePtr := c.scorePool.Get().(*[]float32)
	scores := *scorePtr
	touched := make([]int32, 0, 256)

	for _, qt := range qTokens {
		plist := c.postings[qt]
		if len(plist) == 0 {
			continue
		}
		idf := c.idf[qt]
		k1Plus1 := bm25K1 + 1.0
		for _, p := range plist {
			idx := p.docIdx
			if scores[idx] == 0 {
				touched = append(touched, idx)
			}
			scores[idx] += idf * ((p.tf * k1Plus1) / (p.tf + c.docNorm[idx]))
		}
	}

	qLower := strings.ToLower(req.Query)
	type scored struct {
		it    *IndexedTool
		score float64
	}
	// Maintain only the top-K highest-scoring items in sorted descending order
	// (avoids O(N log N) sorting and slice allocation over 15,000+ touched docs).
	top := make([]scored, 0, topK+1)
	better := func(a, b scored) bool {
		if a.score != b.score {
			return a.score > b.score
		}
		return a.it.FullName < b.it.FullName
	}
	for _, idx := range touched {
		base := float64(scores[idx])
		scores[idx] = 0 // reset buffer slot for pool reuse
		it := c.tools[idx]
		if req.Vertical != "" && it.Vertical != req.Vertical {
			continue
		}
		if req.ReadOnlyOnly && !it.Tool.Annotations.ReadOnlyHint {
			continue
		}
		if len(allow) > 0 && !allow[it.Connector] {
			continue
		}
		boost := 0.0
		if qTokenSet[it.slugNorm] || (strings.Contains(it.slugNorm, "-") && strings.Contains(qLower, it.slugSpaced)) {
			boost += 18.0
		} else if len(it.nameNorm) >= 3 && strings.Contains(qLower, it.nameNorm) {
			boost += 16.0
		}
		if strings.Contains(qLower, it.toolSpaced) {
			boost += 6.0
		}
		cand := scored{it: it, score: base + boost}
		if len(top) == topK && !better(cand, top[topK-1]) {
			continue
		}
		// Binary-insert into tiny sorted slice of size <= topK.
		pos := len(top)
		for pos > 0 && better(cand, top[pos-1]) {
			pos--
		}
		if len(top) < topK {
			top = append(top, scored{})
		}
		copy(top[pos+1:], top[pos:])
		top[pos] = cand
	}
	c.scorePool.Put(scorePtr)

	hits := make([]SearchHit, 0, len(top))
	routedTokens := 0
	for _, m := range top {
		routedTokens += m.it.EstimatedTok
		hits = append(hits, SearchHit{
			FullName:      m.it.FullName,
			Connector:     m.it.Connector,
			ConnectorName: m.it.ConnectorName,
			Vertical:      m.it.Vertical,
			QualityTier:   m.it.QualityTier,
			Verified:      m.it.Verified,
			Score:         math.Round(m.score*10000) / 10000,
			BaseUrl:       m.it.BaseUrl,
			Tool:          m.it.Tool,
		})
	}
	reduction := 0.0
	if c.fullCatalogTokens > 0 {
		reduction = math.Round((1.0-float64(routedTokens)/float64(c.fullCatalogTokens))*10000) / 100
	}
	return SearchResponse{
		Query:                     req.Query,
		CatalogVersion:            c.Bundle.Version,
		TotalToolsIndexed:         len(c.tools),
		VerifiedConnectorCount:    c.VerifiedConnectorCount,
		ListedConnectorCount:      c.ListedConnectorCount,
		UnservedRestExcludedCount: c.UnservedRestExcludedCount,
		FullCatalogTokens:         c.fullCatalogTokens,
		RoutedTokens:              routedTokens,
		TokenReductionPct:         reduction,
		Results:                   hits,
	}
}

// ExecuteTool validates input schema, enforces fail-closed approval on destructive
// tools, guards against path traversal, and compiles the vendor HTTP request.
func (c *Catalog) ExecuteTool(req ExecuteRequest) ExecuteResponse {
	dryRun := true
	if req.DryRun != nil {
		dryRun = *req.DryRun
	}
	if !dryRun {
		return ExecuteResponse{
			OK:     false,
			Tool:   req.Tool,
			DryRun: false,
			Code:   "execution_not_supported",
			Error:  "live tool execution is not supported on /v1/tools/execute; set dry_run=true to validate and compile, or invoke tools via /mcp",
		}
	}
	it, ok := c.GetTool(req.Tool)
	if !ok {
		return ExecuteResponse{
			OK:     false,
			Tool:   req.Tool,
			DryRun: dryRun,
			Code:   "tool_not_found",
			Error:  fmt.Sprintf("tool %q not found in served catalog", req.Tool),
		}
	}
	if it.Tool.Posture == "deny" && !req.Approved {
		return ExecuteResponse{
			OK:        false,
			Tool:      it.FullName,
			Connector: it.Connector,
			Posture:   it.Tool.Posture,
			DryRun:    dryRun,
			Code:      "approval_denied",
			Error:     fmt.Sprintf("destructive tool %q requires explicit approval (approved=true)", it.FullName),
		}
	}

	args := req.Arguments
	if args == nil {
		args = map[string]interface{}{}
	}
	if reqFields, ok := it.Tool.InputSchema["required"].([]interface{}); ok {
		for _, rf := range reqFields {
			field, _ := rf.(string)
			if field == "" {
				continue
			}
			val, exists := args[field]
			if !exists || val == nil || val == "" {
				return ExecuteResponse{
					OK:        false,
					Tool:      it.FullName,
					Connector: it.Connector,
					Posture:   it.Tool.Posture,
					DryRun:    dryRun,
					Code:      "validation_error",
					Error:     fmt.Sprintf("missing required parameter %q", field),
				}
			}
		}
	}

	// Interpolate path parameters safely and block path traversal.
	var validationErr string
	resolvedPath := pathParamRe.ReplaceAllStringFunc(it.Tool.Operation.Path, func(tok string) string {
		key := tok[1 : len(tok)-1]
		val, exists := args[key]
		if !exists {
			validationErr = fmt.Sprintf("missing path parameter %q", key)
			return tok
		}
		str := fmt.Sprint(val)
		if strings.Contains(str, "..") || strings.ContainsAny(str, "\r\n\x00") {
			validationErr = fmt.Sprintf("unsafe path parameter %q rejected", key)
			return tok
		}
		return url.PathEscape(str)
	})
	if validationErr != "" {
		return ExecuteResponse{
			OK:        false,
			Tool:      it.FullName,
			Connector: it.Connector,
			Posture:   it.Tool.Posture,
			DryRun:    dryRun,
			Code:      "validation_error",
			Error:     validationErr,
		}
	}

	fullURL := strings.TrimRight(it.BaseUrl, "/") + resolvedPath
	parsed, err := url.Parse(fullURL)
	if err != nil || parsed.Scheme != "https" || parsed.Host == "" {
		return ExecuteResponse{
			OK:        false,
			Tool:      it.FullName,
			Connector: it.Connector,
			Posture:   it.Tool.Posture,
			DryRun:    dryRun,
			Code:      "ssrf_blocked",
			Error:     "compiled endpoint must be a valid HTTPS origin",
		}
	}

	return ExecuteResponse{
		OK:        true,
		Tool:      it.FullName,
		Connector: it.Connector,
		Posture:   it.Tool.Posture,
		DryRun:    dryRun,
		Request: &CompiledRequest{
			Method: it.Tool.Operation.Method,
			URL:    fullURL,
		},
	}
}

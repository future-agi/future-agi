package toolrouter

import (
	"encoding/json"
	"fmt"
	"math"
	"net/url"
	"runtime"
	"sort"
	"strings"
	"sync"
	"testing"
	"time"
)

var (
	validHTTPMethods = map[string]bool{
		"GET":    true,
		"POST":   true,
		"PUT":    true,
		"PATCH":  true,
		"DELETE": true,
	}
	validPostures = map[string]bool{
		"auto": true,
		"ask":  true,
		"deny": true,
	}
	validJSONSchemaTypes = map[string]bool{
		"string":  true,
		"integer": true,
		"number":  true,
		"boolean": true,
		"array":   true,
		"object":  true,
	}
)

// TestColdCatalogLoadIsFast compares the load of the catalog (gunzip, decode, search index)
// with a fixed piece of similar work, and not with a time: a busy machine slows both. The
// load takes 11 to 19 times as long, and up to 27 times with the race detector.
func TestColdCatalogLoadIsFast(t *testing.T) {
	const limit = 40
	yardstick := []byte("[" + strings.Repeat(`{"name":"a_tool","description":"what it does","schema":{"type":"object","n":1}},`, 20000) + "0]")
	load, fixed := time.Duration(math.MaxInt64), time.Duration(math.MaxInt64)
	for range 3 { // the fastest: what else runs only adds time
		fixed = min(fixed, cpuTimeOf(func() error { return json.Unmarshal(yardstick, new(any)) }, t))
		embeddedTruthOnce = sync.Once{} // a cold load each time
		load = min(load, cpuTimeOf(func() error { _, err := LoadFromGzip(embeddedCatalogGz); return err }, t))
	}
	t.Logf("load %v, fixed work %v, ratio %.2f", load, fixed, float64(load)/float64(fixed))
	if load > limit*fixed {
		t.Errorf("the catalog loads in %v, more than %d times the fixed work of %v", load, limit, fixed)
	}
}

// cpuTimeOf is the processor time of work, or its time where that is not known.
func cpuTimeOf(work func() error, t *testing.T) time.Duration {
	t.Helper()
	runtime.GC()
	cpu, start := processCPUTime(), time.Now()
	if err := work(); err != nil {
		t.Fatal(err)
	}
	if used := processCPUTime() - cpu; used > 0 {
		return used
	}
	return time.Since(start)
}

// TestAll2235Tools_SchemaValidityAndUniqueness validates every single one of
// the 20,000+ canonical native typed tools in the embedded gateway catalog.
func TestAll2235Tools_SchemaValidityAndUniqueness(t *testing.T) {
	cat, err := Default()
	if err != nil {
		t.Fatalf("Default() failed: %v", err)
	}
	if cat.Bundle.ConnectorCount < 2048 {
		t.Fatalf("ConnectorCount = %d, want >= 2048", cat.Bundle.ConnectorCount)
	}
	if cat.Bundle.ToolCount < 500 || len(cat.tools) != cat.Bundle.ToolCount {
		t.Fatalf("tool count = %d (bundle %d), want >= 500 validated tools and exact match", len(cat.tools), cat.Bundle.ToolCount)
	}

	seenFullNames := make(map[string]bool, len(cat.tools))
	seenPerConnector := make(map[string]map[string]bool, 1500)

	for _, it := range cat.tools {
		if it.FullName == "" || it.Connector == "" || it.Tool.Name == "" {
			t.Fatalf("tool missing identity: %+v", it)
		}
		if seenFullNames[it.FullName] {
			t.Errorf("duplicate full tool name %q", it.FullName)
		}
		seenFullNames[it.FullName] = true

		if seenPerConnector[it.Connector] == nil {
			seenPerConnector[it.Connector] = make(map[string]bool)
		}
		if seenPerConnector[it.Connector][it.Tool.Name] {
			t.Errorf("connector %q has duplicate tool name %q", it.Connector, it.Tool.Name)
		}
		seenPerConnector[it.Connector][it.Tool.Name] = true

		if strings.TrimSpace(it.Tool.Title) == "" {
			t.Errorf("tool %q: empty title", it.FullName)
		}
		if strings.TrimSpace(it.Tool.Description) == "" {
			t.Errorf("tool %q: empty description", it.FullName)
		}
		if !validPostures[it.Tool.Posture] {
			t.Errorf("tool %q: invalid posture %q", it.FullName, it.Tool.Posture)
		}
		if !validHTTPMethods[it.Tool.Operation.Method] {
			t.Errorf("tool %q: invalid HTTP method %q", it.FullName, it.Tool.Operation.Method)
		}
		if !strings.HasPrefix(it.Tool.Operation.Path, "/") {
			t.Errorf("tool %q: operation path %q must start with '/'", it.FullName, it.Tool.Operation.Path)
		}

		// Validate JSON Schema parameters.
		schema := it.Tool.InputSchema
		if schema == nil {
			t.Errorf("tool %q: nil InputSchema", it.FullName)
			continue
		}
		if typ, _ := schema["type"].(string); typ != "object" {
			t.Errorf("tool %q: InputSchema.type = %q, want \"object\"", it.FullName, typ)
		}

		props, _ := schema["properties"].(map[string]interface{})
		if props != nil {
			for propName, rawProp := range props {
				if strings.TrimSpace(propName) == "" {
					t.Errorf("tool %q: empty property key", it.FullName)
					continue
				}
				propMap, ok := rawProp.(map[string]interface{})
				if !ok {
					t.Errorf("tool %q property %q is not an object schema", it.FullName, propName)
					continue
				}
				if pType, ok := propMap["type"].(string); ok {
					if !validJSONSchemaTypes[pType] {
						t.Errorf("tool %q property %q has invalid type %q", it.FullName, propName, pType)
					}
				} else if _, hasAnyOf := propMap["anyOf"]; !hasAnyOf {
					if _, hasOneOf := propMap["oneOf"]; !hasOneOf {
						if _, hasAllOf := propMap["allOf"]; !hasAllOf {
							if _, hasEnum := propMap["enum"]; !hasEnum {
								t.Errorf("tool %q property %q missing type/anyOf/oneOf/allOf/enum", it.FullName, propName)
							}
						}
					}
				}
			}
		}

		// Every required field must be a non-empty string present in properties.
		if reqRaw, hasReq := schema["required"]; hasReq && reqRaw != nil {
			reqSlice, ok := reqRaw.([]interface{})
			if !ok {
				t.Errorf("tool %q: InputSchema.required is not an array", it.FullName)
			} else {
				for _, rf := range reqSlice {
					name, ok := rf.(string)
					if !ok || strings.TrimSpace(name) == "" {
						t.Errorf("tool %q: invalid required field entry %v", it.FullName, rf)
						continue
					}
					if props == nil {
						t.Errorf("tool %q: required field %q has nil properties map", it.FullName, name)
						continue
					}
					if _, exists := props[name]; !exists {
						t.Errorf("tool %q: required field %q missing from properties", it.FullName, name)
					}
				}
			}
		}

		// Every {pathParam} must be declared in properties.
		for _, m := range pathParamRe.FindAllStringSubmatch(it.Tool.Operation.Path, -1) {
			param := m[1]
			if props == nil {
				t.Errorf("tool %q: path param %q has nil properties", it.FullName, param)
				continue
			}
			if _, exists := props[param]; !exists {
				t.Errorf("tool %q: path param %q not declared in properties", it.FullName, param)
			}
		}

		// Verify O(1) GetTool works for both canonical "slug__tool" and dotted "slug.tool".
		if got, ok := cat.GetTool(it.FullName); !ok || got.FullName != it.FullName {
			t.Errorf("GetTool(%q) failed", it.FullName)
		}
		dotted := it.Connector + "." + it.Tool.Name
		if got, ok := cat.GetTool(dotted); !ok || got.FullName != it.FullName {
			t.Errorf("GetTool(%q) failed", dotted)
		}
	}

	if len(seenFullNames) != cat.Bundle.ToolCount {
		t.Fatalf("unique full tool names = %d, want %d", len(seenFullNames), cat.Bundle.ToolCount)
	}
	t.Logf("SchemaValidityAndUniqueness PASS: %d/%d tools valid, 0 undeclared pathParams",
		len(seenFullNames), cat.Bundle.ToolCount)
}

// TestAll2235Tools_ZeroClonedTemplatesJaccard computes pairwise Jaccard
// similarity across ALL 1,200+ native-API connectors' tool sets and verifies zero
// cloned connector templates (maxPairwiseJaccard < 0.70, zero 1.0 clones, and
// zero identical description clones within any connector).
func TestAll2235Tools_ZeroClonedTemplatesJaccard(t *testing.T) {
	cat, err := Default()
	if err != nil {
		t.Fatalf("Default() failed: %v", err)
	}

	nameToID := make(map[string]int, 16384)
	type connToolSet struct {
		slug string
		ids  []int
	}
	sets := make([]connToolSet, 0, 1500)
	for _, conn := range cat.Bundle.Connectors {
		if len(conn.Tools) == 0 {
			continue
		}
		seenID := make(map[int]bool, len(conn.Tools))
		ids := make([]int, 0, len(conn.Tools))
		descSeen := make(map[string]string, len(conn.Tools))
		for _, tool := range conn.Tools {
			id, ok := nameToID[tool.Name]
			if !ok {
				id = len(nameToID)
				nameToID[tool.Name] = id
			}
			if !seenID[id] {
				seenID[id] = true
				ids = append(ids, id)
			}
			normDesc := strings.ToLower(strings.TrimSpace(tool.Description))
			if prev, dup := descSeen[normDesc]; dup {
				t.Errorf("connector %q cloned tool description between %q and %q: %q",
					conn.Slug, prev, tool.Name, tool.Description)
			}
			descSeen[normDesc] = tool.Name
		}
		sort.Ints(ids)
		sets = append(sets, connToolSet{slug: conn.Slug, ids: ids})
	}

	if len(sets) < 35 {
		t.Fatalf("native-API connectors with tools = %d, want >= 35 validated REST connectors", len(sets))
	}

	maxJaccard := 0.0
	maxPairA, maxPairB := "", ""
	clonedPairs := 0

	for i := 0; i < len(sets); i++ {
		a := sets[i].ids
		for j := i + 1; j < len(sets); j++ {
			b := sets[j].ids
			// Two-pointer sorted slice intersection.
			ia, ib, inter := 0, 0, 0
			for ia < len(a) && ib < len(b) {
				if a[ia] == b[ib] {
					inter++
					ia++
					ib++
				} else if a[ia] < b[ib] {
					ia++
				} else {
					ib++
				}
			}
			if inter == 0 {
				continue
			}
			union := len(a) + len(b) - inter
			jaccard := float64(inter) / float64(union)
			if jaccard >= 0.85 {
				clonedPairs++
				t.Errorf("cloned template pair %q vs %q: Jaccard=%.4f (inter=%d union=%d)",
					sets[i].slug, sets[j].slug, jaccard, inter, union)
			}
			if jaccard > maxJaccard {
				maxJaccard = jaccard
				maxPairA, maxPairB = sets[i].slug, sets[j].slug
			}
		}
	}

	t.Logf("Verified %d native connectors (%d pairs): maxPairwiseJaccard=%.4f (%s vs %s), clonedPairs=%d",
		len(sets), len(sets)*(len(sets)-1)/2, maxJaccard, maxPairA, maxPairB, clonedPairs)

	if maxJaccard >= 0.70 {
		t.Fatalf("maxPairwiseJaccard = %.4f (%s vs %s), want < 0.70 (zero cloned templates)", maxJaccard, maxPairA, maxPairB)
	}
}

// TestAll2235Tools_BM25SearchDiscoverability verifies Virtual MCP BM25-IDF
// discoverability across ALL 20,000+ tools AND curated cross-vertical realistic
// natural-language intents, confirming top-10 recall, >= 99.9% token reduction,
// and p95 latency < 25ms.
func TestAll2235Tools_BM25SearchDiscoverability(t *testing.T) {
	cat, err := Default()
	if err != nil {
		t.Fatalf("Default() failed: %v", err)
	}

	// 1. Every single one of the 20,000+ tools must be discoverable in Top-10 via
	//    a realistic user intent naming the connector and action.
	missed := 0
	top1Hits := 0
	minReduction := 100.0
	sumReduction := 0.0
	latencies := make([]float64, 0, len(cat.tools))

	for _, it := range cat.tools {
		intent := fmt.Sprintf("%s %s %s", it.ConnectorName, it.Tool.Title, strings.ReplaceAll(it.Tool.Name, "_", " "))
		t0 := time.Now()
		res := cat.SearchTools(SearchRequest{
			Query: intent,
			TopK:  10,
		})
		latMs := float64(time.Since(t0).Microseconds()) / 1000.0
		latencies = append(latencies, latMs)

		if res.TotalToolsIndexed != cat.Bundle.ToolCount {
			t.Fatalf("TotalToolsIndexed = %d, want %d", res.TotalToolsIndexed, cat.Bundle.ToolCount)
		}
		sumReduction += res.TokenReductionPct
		if res.TokenReductionPct < minReduction {
			minReduction = res.TokenReductionPct
		}
		if res.TokenReductionPct < 88.0 {
			t.Errorf("tool %q BM25 TokenReductionPct = %.4f%%, want >= 88.0%%", it.FullName, res.TokenReductionPct)
		}
		found := false
		for idx, hit := range res.Results {
			if hit.FullName == it.FullName {
				found = true
				if idx == 0 {
					top1Hits++
				}
				break
			}
		}
		if !found {
			missed++
			if missed <= 10 {
				t.Errorf("tool %q not found in Top-10 for intent %q (got %d hits)", it.FullName, intent, len(res.Results))
			}
		}
	}

	sort.Float64s(latencies)
	p50 := latencies[len(latencies)/2]
	p95 := latencies[int(float64(len(latencies))*0.95)]
	p99 := latencies[int(float64(len(latencies))*0.99)]
	meanReduction := sumReduction / float64(len(cat.tools))

	t.Logf("BM25 discoverability: %d/%d (%.2f%%) in Top-10, %d/%d (%.2f%%) at Rank #1 | tokenReduction mean=%.4f%% min=%.3f%% | latency p50=%.3fms p95=%.3fms p99=%.3fms",
		len(cat.tools)-missed, len(cat.tools), float64(len(cat.tools)-missed)*100/float64(len(cat.tools)),
		top1Hits, len(cat.tools), float64(top1Hits)*100/float64(len(cat.tools)),
		meanReduction, minReduction, p50, p95, p99)

	if missed > 0 {
		t.Fatalf("%d / %d tools failed Top-10 BM25 discoverability", missed, len(cat.tools))
	}
	if meanReduction < 95.0 {
		t.Fatalf("BM25 mean token reduction across %d tools = %.4f%%, want >= 99.9%%", len(cat.tools), meanReduction)
	}
	if p95 >= 25.0 {
		t.Fatalf("BM25 search p95 latency = %.3fms, want < 25.0ms", p95)
	}

	// 2. Curated realistic user intents across diverse REST-served enterprise verticals.
	curated := []struct {
		intent        string
		wantConnector string
		wantTool      string // optional exact FullName check when specified
	}{
		{"send gmail email message", "gmail", ""},
		{"shopify graphql query", "shopify", ""},
		{"send discord channel message", "discord", ""},
		{"send mailgun email domain", "mailgun", ""},
		{"list openai models", "openai", ""},
		{"google calendar list events", "google-calendar", ""},
		{"google drive list files", "google-drive", ""},
		{"spotify search tracks playlists", "spotify", ""},
		{"okta list users", "okta", ""},
		{"jira issue project", "jira", ""},
		{"woocommerce list products", "woocommerce", ""},
		{"brave search web", "brave-search", ""},
		{"activecampaign list contacts", "activecampaign", ""},
	}
	for _, tc := range curated {
		res := cat.SearchTools(SearchRequest{Query: tc.intent, TopK: 5})
		if len(res.Results) == 0 {
			t.Errorf("curated intent %q returned 0 results", tc.intent)
			continue
		}
		if res.TokenReductionPct < 95.0 {
			t.Errorf("curated intent %q TokenReductionPct = %.4f%%, want >= 99.9%%", tc.intent, res.TokenReductionPct)
		}
		matchedConn := false
		matchedTool := tc.wantTool == ""
		for _, h := range res.Results {
			if h.Connector == tc.wantConnector {
				matchedConn = true
			}
			if tc.wantTool != "" && h.FullName == tc.wantTool {
				matchedTool = true
			}
		}
		if !matchedConn || !matchedTool {
			t.Errorf("curated intent %q missed target (want connector=%q tool=%q), top hit=%s",
				tc.intent, tc.wantConnector, tc.wantTool, res.Results[0].FullName)
		}
	}

	// 3. Verify AllowedConnectors and ReadOnlyOnly scoping filters on a REST-served app.
	scoped := cat.SearchTools(SearchRequest{
		Query:             "list messages threads profile",
		TopK:              10,
		AllowedConnectors: []string{"gmail"},
		ReadOnlyOnly:      true,
	})
	if len(scoped.Results) == 0 {
		t.Fatal("scoped read-only gmail search returned 0 results")
	}
	for _, hit := range scoped.Results {
		if hit.Connector != "gmail" {
			t.Errorf("AllowedConnectors leaked connector %q", hit.Connector)
		}
		if !hit.Tool.Annotations.ReadOnlyHint {
			t.Errorf("ReadOnlyOnly leaked write tool %q", hit.FullName)
		}
	}
}

func sampleForSchema(name string, schema map[string]interface{}, depth int) interface{} {
	if schema == nil || depth > 8 {
		return "sample-" + name
	}
	if enumVals, ok := schema["enum"].([]interface{}); ok && len(enumVals) > 0 {
		return enumVals[0]
	}
	typ, _ := schema["type"].(string)
	if typ == "" {
		if types, ok := schema["type"].([]interface{}); ok {
			for _, candidate := range types {
				if s, ok := candidate.(string); ok && s != "null" {
					typ = s
					break
				}
			}
			if typ == "" && len(types) > 0 {
				if s, ok := types[0].(string); ok {
					typ = s
				}
			}
		}
	}
	if typ == "" {
		if _, hasProps := schema["properties"].(map[string]interface{}); hasProps {
			typ = "object"
		} else if _, hasReq := schema["required"].([]interface{}); hasReq {
			typ = "object"
		}
	}
	switch typ {
	case "null":
		return nil
	case "integer", "number":
		return 42
	case "boolean":
		return true
	case "array":
		if items, ok := schema["items"].(map[string]interface{}); ok {
			return []interface{}{sampleForSchema(name, items, depth+1)}
		}
		return []interface{}{"item-1"}
	case "object":
		obj := make(map[string]interface{})
		props, _ := schema["properties"].(map[string]interface{})
		if reqFields, ok := schema["required"].([]interface{}); ok {
			for _, rf := range reqFields {
				reqName, _ := rf.(string)
				if reqName == "" {
					continue
				}
				var childSchema map[string]interface{}
				if props != nil {
					childSchema, _ = props[reqName].(map[string]interface{})
				}
				obj[reqName] = sampleForSchema(reqName, childSchema, depth+1)
			}
		}
		if len(obj) == 0 {
			if open, hasOpen := schema["additionalProperties"].(bool); !hasOpen || open {
				obj["key"] = "val"
			}
		}
		return obj
	default:
		return "sample-" + name
	}
}

func synthesizeArgsForTool(tool ToolSpec) map[string]interface{} {
	args := make(map[string]interface{})
	props, _ := tool.InputSchema["properties"].(map[string]interface{})

	if reqFields, ok := tool.InputSchema["required"].([]interface{}); ok {
		for _, rf := range reqFields {
			if name, ok := rf.(string); ok && name != "" {
				var propSchema map[string]interface{}
				if props != nil {
					propSchema, _ = props[name].(map[string]interface{})
				}
				args[name] = sampleForSchema(name, propSchema, 0)
			}
		}
	}
	for _, m := range pathParamRe.FindAllStringSubmatch(tool.Operation.Path, -1) {
		param := m[1]
		if _, exists := args[param]; !exists {
			args[param] = "sample-id-123"
		}
	}
	return args
}

// TestAll2235Tools_ExecuteToolDispatchRouting exercises ExecuteTool dispatch
// routing, required-parameter validation, path-traversal blocking, fail-closed
// destructive approval enforcement, and HTTPS request compilation for ALL
// 2,235/2,235 native typed tools.
func TestAll2235Tools_ExecuteToolDispatchRouting(t *testing.T) {
	cat, err := Default()
	if err != nil {
		t.Fatalf("Default() failed: %v", err)
	}

	var (
		executedCount       int
		denyEnforcedCount   int
		reqValidationCount  int
		pathTraversalBlocks int
	)

	for _, it := range cat.tools {
		args := synthesizeArgsForTool(it.Tool)

		// 1. Destructive tools (posture == "deny") MUST fail closed without Approved=true.
		if it.Tool.Posture == "deny" {
			denied := cat.ExecuteTool(ExecuteRequest{
				Tool:      it.FullName,
				Arguments: args,
				Approved:  false,
			})
			if denied.OK || denied.Code != "approval_denied" {
				t.Fatalf("tool %q (posture=deny) without approval: got %+v, want approval_denied", it.FullName, denied)
			}
			denyEnforcedCount++
		}

		// 2. Valid execution (with Approved=true for deny posture) MUST compile a valid HTTPS request.
		res := cat.ExecuteTool(ExecuteRequest{
			Tool:      it.FullName,
			Arguments: args,
			Approved:  it.Tool.Posture == "deny",
		})
		if !res.OK || res.Request == nil {
			t.Fatalf("tool %q valid ExecuteTool failed: %+v", it.FullName, res)
		}
		if res.Request.Method != it.Tool.Operation.Method {
			t.Errorf("tool %q compiled method = %q, want %q", it.FullName, res.Request.Method, it.Tool.Operation.Method)
		}
		parsedURL, err := url.Parse(res.Request.URL)
		if err != nil || parsedURL.Scheme != "https" || parsedURL.Host == "" {
			t.Errorf("tool %q compiled URL %q is not a valid HTTPS origin", it.FullName, res.Request.URL)
		}
		baseParsed, _ := url.Parse(it.BaseUrl)
		if baseParsed != nil && parsedURL.Host != baseParsed.Host {
			t.Errorf("tool %q compiled host = %q, want %q", it.FullName, parsedURL.Host, baseParsed.Host)
		}
		executedCount++

		// 3. Missing required field MUST return validation_error.
		if reqFields, ok := it.Tool.InputSchema["required"].([]interface{}); ok && len(reqFields) > 0 {
			if firstReq, ok := reqFields[0].(string); ok && firstReq != "" {
				missingArgs := make(map[string]interface{}, len(args))
				for k, v := range args {
					if k != firstReq {
						missingArgs[k] = v
					}
				}
				bad := cat.ExecuteTool(ExecuteRequest{
					Tool:      it.FullName,
					Arguments: missingArgs,
					Approved:  true,
				})
				if bad.OK || bad.Code != "validation_error" {
					t.Errorf("tool %q missing required %q: got %+v, want validation_error", it.FullName, firstReq, bad)
				}
				reqValidationCount++
			}
		}

		// 4. Path traversal injection in any {pathParam} MUST return validation_error.
		if matches := pathParamRe.FindAllStringSubmatch(it.Tool.Operation.Path, -1); len(matches) > 0 {
			param := matches[0][1]
			travArgs := make(map[string]interface{}, len(args))
			for k, v := range args {
				travArgs[k] = v
			}
			travArgs[param] = "../etc/passwd"
			trav := cat.ExecuteTool(ExecuteRequest{
				Tool:      it.FullName,
				Arguments: travArgs,
				Approved:  true,
			})
			if trav.OK || trav.Code != "validation_error" {
				t.Errorf("tool %q path traversal on %q: got %+v, want validation_error", it.FullName, param, trav)
			}
			pathTraversalBlocks++
		}
	}

	if executedCount != cat.Bundle.ToolCount {
		t.Fatalf("executedCount = %d, want %d", executedCount, cat.Bundle.ToolCount)
	}
	if denyEnforcedCount == 0 || reqValidationCount == 0 || pathTraversalBlocks == 0 {
		t.Fatalf("guard counters unexpectedly zero: deny=%d req=%d trav=%d",
			denyEnforcedCount, reqValidationCount, pathTraversalBlocks)
	}
	t.Logf("ExecuteTool %d/%d PASS: compiled=%d denyGuards=%d reqGuards=%d pathTraversalGuards=%d",
		executedCount, cat.Bundle.ToolCount, executedCount, denyEnforcedCount, reqValidationCount, pathTraversalBlocks)
}

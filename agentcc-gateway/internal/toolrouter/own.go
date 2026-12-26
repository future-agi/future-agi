package toolrouter

import (
	"math"
	"slices"
	"strings"
)

// OwnTool is a tool that the caller can call on the gateway's MCP endpoint: one of
// a server that its organization has connected. The catalog says what could be
// connected, these are what is there.
type OwnTool struct {
	Name   string // the name to call it by
	Server string
	Spec   ToolSpec
}

// ListedTool is one entry of a listing.
type ListedTool struct {
	*IndexedTool
	Callable bool `json:"callable"`
}

func (t OwnTool) indexed() *IndexedTool {
	return &IndexedTool{FullName: t.Name, Connector: t.Server, ConnectorName: t.Server, Tool: t.Spec, EstimatedTok: t.tokens()}
}

func (t OwnTool) tokens() int {
	return max((len(t.Name)+len(t.Spec.Title)+len(t.Spec.Description)+estimateSchemaBytes(t.Spec.InputSchema))/4, 32)
}

// ListWithOwn is one page of the tools: the caller's own before those of the catalog.
// A tool of the catalog that is one of them too is listed once, as the caller's.
func (c *Catalog) ListWithOwn(own []OwnTool, connector, vertical string, readOnlyOnly bool, offset, limit int) ([]ListedTool, int) {
	limit, offset = listLimit(limit), max(offset, 0)
	all := make([]ListedTool, 0, len(own))
	named := make(map[string]bool, len(own))
	for _, t := range own {
		named[t.Name] = true
		// A vertical is a part of the catalog.
		if vertical == "" && (connector == "" || t.Server == connector) && (!readOnlyOnly || t.Spec.Annotations.ReadOnlyHint) {
			all = append(all, ListedTool{IndexedTool: t.indexed(), Callable: true})
		}
	}
	for _, it := range c.matching(connector, vertical, readOnlyOnly) {
		if !named[it.FullName] {
			all = append(all, ListedTool{IndexedTool: it})
		} else if vertical != "" {
			all = append(all, ListedTool{IndexedTool: it, Callable: true})
		}
	}
	from := min(offset, len(all))
	return all[from:min(from+limit, len(all))], len(all)
}

// SearchWithOwn is SearchTools with the caller's own tools that match before those of
// the catalog, at most as many as were asked for together.
func (c *Catalog) SearchWithOwn(req SearchRequest, own []OwnTool) SearchResponse {
	resp := c.SearchTools(req)
	resp.OwnToolCount = len(own)
	if len(own) == 0 {
		return resp
	}
	callable := make(map[string]bool, len(own))
	for _, t := range own {
		callable[t.Name] = true
	}
	hits := make([]SearchHit, 0, len(resp.Results)) // JSON [], not null
	if req.Vertical == "" {
		hits = append(hits, rankOwn(req, own)...)
	}
	listed := make(map[string]bool, len(hits))
	// The scores still go down the list: those of the caller's tools begin above the
	// best of the catalog.
	var best float64
	if len(resp.Results) > 0 {
		best = resp.Results[0].Score
	}
	for i := range hits {
		listed[hits[i].FullName] = true
		hits[i].Score = math.Round((hits[i].Score+best)*10000) / 10000
	}
	for _, h := range resp.Results {
		if !listed[h.FullName] {
			h.Callable = callable[h.FullName]
			hits = append(hits, h)
		}
	}
	resp.Results = hits[:min(len(hits), searchLimit(req.TopK))]
	resp.RoutedTokens = 0
	tokens := make(map[string]int, len(own))
	for _, t := range own {
		tokens[t.Name] = t.tokens()
		resp.FullCatalogTokens += tokens[t.Name]
	}
	for _, h := range resp.Results {
		if n, ok := tokens[h.FullName]; ok {
			resp.RoutedTokens += n
		} else if it, ok := c.toolsByFullName[h.FullName]; ok {
			resp.RoutedTokens += it.EstimatedTok
		}
	}
	resp.TokenReductionPct = reductionPct(resp.RoutedTokens, resp.FullCatalogTokens)
	return resp
}

// rankOwn is the caller's tools that share a word with the query, best first: a word
// in a tool's name, title or server counts 3, in its description 1, and the whole
// name 100. Equal ones go by name.
func rankOwn(req SearchRequest, own []OwnTool) []SearchHit {
	words := map[string]bool{}
	for _, w := range tokenize(req.Query) {
		words[w] = true
	}
	var hits []SearchHit
	for _, t := range own {
		if req.ReadOnlyOnly && !t.Spec.Annotations.ReadOnlyHint || len(req.AllowedConnectors) > 0 && !slices.Contains(req.AllowedConnectors, t.Server) {
			continue
		}
		score := 0.0
		if strings.EqualFold(strings.TrimSpace(req.Query), t.Name) {
			score = 100
		}
		name, description := wordsOf(t.Name, t.Spec.Title, t.Server), wordsOf(t.Spec.Description)
		for w := range words {
			if name[w] {
				score += 3
			}
			if description[w] {
				score++
			}
		}
		if score > 0 {
			hits = append(hits, SearchHit{FullName: t.Name, Connector: t.Server, ConnectorName: t.Server, Score: score, Tool: t.Spec, Callable: true})
		}
	}
	slices.SortFunc(hits, func(a, b SearchHit) int {
		if a.Score != b.Score {
			return int(b.Score - a.Score)
		}
		return strings.Compare(a.FullName, b.FullName)
	})
	return hits
}

func wordsOf(texts ...string) map[string]bool {
	words := map[string]bool{}
	for _, text := range texts {
		for _, w := range tokenize(text) {
			words[w] = true
		}
	}
	return words
}

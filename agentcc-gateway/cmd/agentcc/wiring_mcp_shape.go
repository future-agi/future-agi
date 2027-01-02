package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/policy"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/oklog/ulid/v2"
	"github.com/redis/go-redis/v9"
)

const (
	resultHandlePrefix   = "mcp://fagi/results/"
	defaultSpillTTL      = 15 * time.Minute
	defaultSpillMaxBytes = 8 << 20
	maxMemorySpills      = 2048
)

type spillRecord struct {
	OrgID          string          `json:"org_id"`
	PrincipalScope string          `json:"principal_scope"`
	RunID          string          `json:"run_id,omitempty"`
	Raw            json.RawMessage `json:"raw"`
	ExpiresAt      time.Time       `json:"expires_at"`
}

type spillStore interface {
	Put(ctx context.Context, id string, rec spillRecord, ttl time.Duration) error
	Get(ctx context.Context, id string) (spillRecord, bool, error)
}

type memorySpillStore struct {
	mu      sync.RWMutex
	entries map[string]spillRecord
	now     func() time.Time
}

func newMemorySpillStore(now func() time.Time) *memorySpillStore {
	if now == nil {
		now = time.Now
	}
	return &memorySpillStore{
		entries: make(map[string]spillRecord),
		now:     now,
	}
}

func (m *memorySpillStore) Put(_ context.Context, id string, rec spillRecord, ttl time.Duration) error {
	now := m.now()
	if rec.ExpiresAt.IsZero() {
		rec.ExpiresAt = now.Add(ttl)
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	if len(m.entries) >= maxMemorySpills {
		for k, e := range m.entries {
			if now.After(e.ExpiresAt) {
				delete(m.entries, k)
			}
		}
		if len(m.entries) >= maxMemorySpills {
			for k := range m.entries {
				delete(m.entries, k)
				break
			}
		}
	}
	m.entries[id] = rec
	return nil
}

func (m *memorySpillStore) Get(_ context.Context, id string) (spillRecord, bool, error) {
	now := m.now()
	m.mu.RLock()
	rec, ok := m.entries[id]
	m.mu.RUnlock()
	if !ok || now.After(rec.ExpiresAt) {
		return spillRecord{}, false, nil
	}
	return rec, true, nil
}

type redisSpillStore struct {
	client *redisstate.Client
	prefix string
}

func newSpillStore(client *redisstate.Client, prefix string) spillStore {
	if client == nil {
		return newMemorySpillStore(nil)
	}
	return &redisSpillStore{client: client, prefix: prefix}
}

func (r *redisSpillStore) key(id string) string {
	return r.prefix + "mcp:v1:spill:" + id
}

func (r *redisSpillStore) Put(ctx context.Context, id string, rec spillRecord, ttl time.Duration) error {
	encoded, err := json.Marshal(rec)
	if err != nil {
		return err
	}
	return r.client.Run(func(rdb redis.UniversalClient) error {
		return rdb.Set(ctx, r.key(id), encoded, ttl).Err()
	})
}

func (r *redisSpillStore) Get(ctx context.Context, id string) (spillRecord, bool, error) {
	var raw []byte
	var found bool
	err := r.client.Run(func(rdb redis.UniversalClient) error {
		b, err := rdb.Get(ctx, r.key(id)).Bytes()
		if errors.Is(err, redis.Nil) {
			return nil
		}
		if err != nil {
			return err
		}
		raw = b
		found = true
		return nil
	})
	if err != nil || !found {
		return spillRecord{}, false, err
	}
	var rec spillRecord
	if err := json.Unmarshal(raw, &rec); err != nil {
		return spillRecord{}, false, err
	}
	return rec, true, nil
}

// MCPResultShaper enforces org MCPShapingConfig (JSON-pointer projection and
// budget_bytes truncation with principal-bound spill handles) and implements
// mcp.ResultShaper.
type MCPResultShaper struct {
	store         spillStore
	spillTTL      time.Duration
	spillMaxBytes int64
	now           func() time.Time
}

var _ mcp.ResultShaper = (*MCPResultShaper)(nil)

// initMCPShape is the MCP wiring step "shape" (mcpWiringOrder).
func initMCPShape(d *wiringDeps, deps *mcp.Deps) error {
	if d.cfg == nil || !d.cfg.MCP.Enabled {
		return nil
	}
	ttl := d.cfg.MCP.Shaping.SpillTTL
	if ttl <= 0 {
		ttl = defaultSpillTTL
	}
	maxBytes := d.cfg.MCP.Shaping.SpillMaxBytes
	if maxBytes <= 0 {
		maxBytes = defaultSpillMaxBytes
	}
	deps.ResultShaper = newMCPResultShaper(newSpillStore(d.redis, redisKeyPrefix(d.cfg)), ttl, maxBytes)
	return nil
}

func newMCPResultShaper(store spillStore, ttl time.Duration, maxBytes int64) *MCPResultShaper {
	if store == nil {
		store = newMemorySpillStore(nil)
	}
	if ttl <= 0 {
		ttl = defaultSpillTTL
	}
	if maxBytes <= 0 {
		maxBytes = defaultSpillMaxBytes
	}
	return &MCPResultShaper{
		store:         store,
		spillTTL:      ttl,
		spillMaxBytes: maxBytes,
		now:           time.Now,
	}
}

type shapedEvidence struct {
	OriginalBytes int    `json:"original_bytes"`
	ShapedBytes   int    `json:"shaped_bytes"`
	Projected     bool   `json:"projected,omitempty"`
	Truncated     bool   `json:"truncated,omitempty"`
	SpillURI      string `json:"spill_uri,omitempty"`
}

// Shape enforces per-tool JSON-pointer projection and budget_bytes caps after
// scanResult. When mcp.shaping has no matching rule, result passes unchanged.
func (s *MCPResultShaper) Shape(cc *mcp.CallContext, result json.RawMessage) json.RawMessage {
	if len(result) == 0 || cc == nil || cc.OrgConfig == nil || cc.OrgConfig.MCP == nil || cc.OrgConfig.MCP.Shaping == nil {
		return result
	}
	rule := matchShapingRule(cc.OrgConfig.MCP.Shaping.PerTool, cc)
	if rule == nil {
		return result
	}

	origLen := len(result)
	current := result
	projected := false
	truncated := false
	spillURI := ""

	if len(rule.Project) > 0 {
		if next, ok := projectResult(current, rule.Project); ok {
			current = next
			projected = true
		}
	}

	if rule.BudgetBytes != nil && *rule.BudgetBytes > 0 && len(current) > *rule.BudgetBytes {
		budget := *rule.BudgetBytes
		if int64(len(current)) <= s.spillMaxBytes {
			id := ulid.Make().String()
			rec := spillRecord{
				OrgID:          cc.Principal.OrgID,
				PrincipalScope: principalScope(cc.Principal),
				RunID:          spillRunID(cc),
				Raw:            append(json.RawMessage(nil), current...),
				ExpiresAt:      s.now().Add(s.spillTTL),
			}
			if err := s.store.Put(cc.Context(), id, rec, s.spillTTL); err == nil {
				spillURI = resultHandlePrefix + id
			} else {
				slog.Warn("mcp result shaper failed to spill oversized result",
					"org_id", cc.Principal.OrgID, "tool", cc.Tool.ExposedName, "error", err)
			}
		}
		current = truncateToBudget(current, budget, origLen, spillURI)
		truncated = true
	}

	if projected || truncated {
		cc.SetEvidence("shaped", shapedEvidence{
			OriginalBytes: origLen,
			ShapedBytes:   len(current),
			Projected:     projected,
			Truncated:     truncated,
			SpillURI:      spillURI,
		})
	}
	return current
}

// Read serves a spilled result back to the exact same org, principal, and run
// via resources/read on mcp://fagi/results/<id>.
func (s *MCPResultShaper) Read(cc *mcp.CallContext, uri string) (json.RawMessage, bool) {
	if cc == nil || !strings.HasPrefix(uri, resultHandlePrefix) {
		return nil, false
	}
	id := strings.TrimPrefix(uri, resultHandlePrefix)
	if id == "" || strings.ContainsAny(id, "/\\ \t\r\n") {
		return nil, false
	}
	rec, ok, err := s.store.Get(cc.Context(), id)
	if err != nil || !ok {
		return nil, false
	}
	if !rec.ExpiresAt.IsZero() && s.now().After(rec.ExpiresAt) {
		return nil, false
	}
	if rec.OrgID != cc.Principal.OrgID || rec.PrincipalScope != principalScope(cc.Principal) {
		return nil, false
	}
	if rec.RunID != "" && spillRunID(cc) != rec.RunID {
		return nil, false
	}
	res, err := json.Marshal(mcp.ReadResourceResult{
		Contents: []mcp.ResourceContent{{
			URI:      uri,
			MIMEType: "application/json",
			Text:     string(rec.Raw),
		}},
	})
	if err != nil {
		return nil, false
	}
	return res, true
}

func principalScope(p mcp.Principal) string {
	return string(p.Kind) + "|" + p.KeyID + "|" + p.UserID + "|" + p.ClientID
}

func spillRunID(cc *mcp.CallContext) string {
	if cc == nil {
		return ""
	}
	if id := strings.TrimSpace(cc.Agent.RunID); id != "" {
		return id
	}
	return strings.TrimSpace(cc.SessionID)
}

func matchShapingRule(perTool map[string]*tenant.MCPShapingToolConfig, cc *mcp.CallContext) *tenant.MCPShapingToolConfig {
	if len(perTool) == 0 {
		return nil
	}
	candidates := shapeToolCandidates(cc)
	if len(candidates) == 0 {
		return nil
	}
	keys := make([]string, 0, len(perTool))
	for k := range perTool {
		keys = append(keys, k)
	}
	slices.Sort(keys)

	var best *tenant.MCPShapingToolConfig
	bestSpec := -1
	for _, pat := range keys {
		rule := perTool[pat]
		if rule == nil {
			continue
		}
		matched := false
		for _, c := range candidates {
			if policy.MatchGlob(pat, c) {
				matched = true
				break
			}
		}
		if !matched {
			continue
		}
		spec := globSpecificity(pat)
		if spec > bestSpec {
			bestSpec = spec
			best = rule
		}
	}
	return best
}

func shapeToolCandidates(cc *mcp.CallContext) []string {
	out := make([]string, 0, 4)
	add := func(s string) {
		if s != "" && !slices.Contains(out, s) {
			out = append(out, s)
		}
	}
	add(cc.Tool.ExposedName)
	if cc.Upstream.ServerID != "" && cc.Tool.UpstreamName != "" {
		add(cc.Upstream.ServerID + "/" + cc.Tool.UpstreamName)
		add(cc.Upstream.ServerID + "__" + cc.Tool.UpstreamName)
	}
	add(cc.Tool.UpstreamName)
	return out
}

func globSpecificity(pat string) int {
	score := 0
	for _, r := range pat {
		if r != '*' && r != '?' {
			score++
		}
	}
	return score
}

// --- JSON-Pointer Projection (RFC 6901) ---

func projectResult(raw json.RawMessage, pointers []string) (json.RawMessage, bool) {
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var root any
	if err := dec.Decode(&root); err != nil {
		return raw, false
	}

	// If root is an MCP ToolCallResult envelope, project intelligently:
	// 1. Direct top-level pointer match (e.g. /structuredContent/items or /content/0)
	// 2. Else project inside structuredContent if present
	// 3. Else project JSON embedded inside text content blocks
	if obj, ok := root.(map[string]any); ok && isMCPToolResultEnvelope(obj) {
		if topHit := anyPointerMatches(obj, pointers); topHit {
			projected, ok := projectValue(obj, pointers)
			if ok {
				if pObj, isMap := projected.(map[string]any); isMap {
					if isErr, exists := obj["isError"]; exists {
						if _, has := pObj["isError"]; !has {
							pObj["isError"] = isErr
						}
					}
				}
				if out, err := json.Marshal(projected); err == nil {
					return out, true
				}
			}
		}

		if sc, hasSC := obj["structuredContent"]; hasSC && sc != nil {
			if projSC, ok := projectValue(sc, pointers); ok {
				obj["structuredContent"] = projSC
				if contentArr, hasC := obj["content"].([]any); hasC {
					projectJSONContentBlocks(contentArr, pointers)
				}
				if out, err := json.Marshal(obj); err == nil {
					return out, true
				}
			}
		}

		if contentArr, hasC := obj["content"].([]any); hasC {
			if projectJSONContentBlocks(contentArr, pointers) {
				if out, err := json.Marshal(obj); err == nil {
					return out, true
				}
			}
		}
		return raw, false
	}

	projected, ok := projectValue(root, pointers)
	if !ok {
		return raw, false
	}
	out, err := json.Marshal(projected)
	if err != nil {
		return raw, false
	}
	return out, true
}

func isMCPToolResultEnvelope(obj map[string]any) bool {
	if _, hasContent := obj["content"]; hasContent {
		return true
	}
	if _, hasSC := obj["structuredContent"]; hasSC {
		return true
	}
	return false
}

func projectJSONContentBlocks(blocks []any, pointers []string) bool {
	changed := false
	for _, item := range blocks {
		part, ok := item.(map[string]any)
		if !ok {
			continue
		}
		if typ, _ := part["type"].(string); typ != "text" {
			continue
		}
		text, _ := part["text"].(string)
		trimmed := strings.TrimSpace(text)
		if len(trimmed) == 0 || (trimmed[0] != '{' && trimmed[0] != '[') {
			continue
		}
		dec := json.NewDecoder(strings.NewReader(trimmed))
		dec.UseNumber()
		var parsed any
		if err := dec.Decode(&parsed); err != nil {
			continue
		}
		if proj, ok := projectValue(parsed, pointers); ok {
			if out, err := json.Marshal(proj); err == nil {
				part["text"] = string(out)
				changed = true
			}
		}
	}
	return changed
}

func parseJSONPointer(ptr string) ([]string, bool) {
	if ptr == "" {
		return nil, true
	}
	if !strings.HasPrefix(ptr, "/") {
		return nil, false
	}
	rawParts := strings.Split(ptr[1:], "/")
	parts := make([]string, len(rawParts))
	for i, p := range rawParts {
		// RFC 6901 unescaping order: ~1 -> /, then ~0 -> ~.
		p = strings.ReplaceAll(p, "~1", "/")
		p = strings.ReplaceAll(p, "~0", "~")
		parts[i] = p
	}
	return parts, true
}

func anyPointerMatches(root any, pointers []string) bool {
	for _, ptr := range pointers {
		tokens, ok := parseJSONPointer(ptr)
		if !ok {
			continue
		}
		if len(tokens) == 0 {
			return true
		}
		if _, found := resolvePointer(root, tokens); found {
			return true
		}
	}
	return false
}

func projectValue(root any, pointers []string) (any, bool) {
	out := map[string]any{}
	matchedAny := false
	for _, ptr := range pointers {
		tokens, ok := parseJSONPointer(ptr)
		if !ok {
			continue
		}
		if len(tokens) == 0 {
			return root, true
		}
		val, found := resolvePointer(root, tokens)
		if !found {
			continue
		}
		matchedAny = true
		insertPath(out, tokens, val)
	}
	if !matchedAny {
		return nil, false
	}
	return out, true
}

func resolvePointer(cur any, tokens []string) (any, bool) {
	if len(tokens) == 0 {
		return cur, true
	}
	tok := tokens[0]
	rest := tokens[1:]
	switch x := cur.(type) {
	case map[string]any:
		val, ok := x[tok]
		if !ok {
			return nil, false
		}
		return resolvePointer(val, rest)
	case []any:
		if tok == "*" {
			out := make([]any, 0, len(x))
			anyFound := false
			for _, elem := range x {
				if v, ok := resolvePointer(elem, rest); ok {
					out = append(out, v)
					anyFound = true
				}
			}
			return out, anyFound
		}
		idx, err := strconv.Atoi(tok)
		if err != nil || idx < 0 || idx >= len(x) {
			return nil, false
		}
		return resolvePointer(x[idx], rest)
	default:
		return nil, false
	}
}

func insertPath(dst map[string]any, tokens []string, val any) {
	cur := dst
	for i := 0; i < len(tokens)-1; i++ {
		seg := tokens[i]
		if seg == "*" {
			seg = "items"
		}
		next, ok := cur[seg].(map[string]any)
		if !ok {
			next = map[string]any{}
			cur[seg] = next
		}
		cur = next
	}
	last := tokens[len(tokens)-1]
	if last == "*" {
		last = "items"
	}
	cur[last] = val
}

// --- Budget Truncation ---

func truncateToBudget(raw json.RawMessage, budget, origLen int, spillURI string) json.RawMessage {
	var envelope map[string]any
	isEnvelope := json.Unmarshal(raw, &envelope) == nil && envelope != nil && isMCPToolResultEnvelope(envelope)

	if isEnvelope {
		var tr mcp.ToolCallResult
		_ = json.Unmarshal(raw, &tr)
		var textBuf strings.Builder
		for _, part := range tr.Content {
			if part.Text != "" {
				if textBuf.Len() > 0 {
					textBuf.WriteByte('\n')
				}
				textBuf.WriteString(part.Text)
			}
		}
		if textBuf.Len() == 0 && len(tr.StructuredContent) > 0 {
			textBuf.Write(tr.StructuredContent)
		}
		fullPreview := textBuf.String()
		if fullPreview == "" {
			fullPreview = string(raw)
		}

		note := ""
		if spillURI != "" {
			note = "\n[truncated from " + strconv.Itoa(origLen) + " bytes; full result at " + spillURI + "]"
		} else {
			note = "\n[truncated from " + strconv.Itoa(origLen) + " bytes]"
		}

		buildEnvelope := func(previewLen int, includeLink bool) json.RawMessage {
			parts := []mcp.ContentPart{{
				Type: "text",
				Text: truncateUTF8(fullPreview, previewLen) + note,
			}}
			if includeLink && spillURI != "" {
				parts = append(parts, mcp.ContentPart{
					Type:     "resource_link",
					URI:      spillURI,
					Name:     "full_result",
					MIMEType: "application/json",
				})
			}
			out, _ := json.Marshal(mcp.ToolCallResult{
				Content: parts,
				IsError: tr.IsError,
			})
			return out
		}

		maxPreview := budget
		if maxPreview > len(fullPreview) {
			maxPreview = len(fullPreview)
		}
		for _, includeLink := range []bool{true, false} {
			hi := maxPreview
			for hi >= 0 {
				candidate := buildEnvelope(hi, includeLink)
				if len(candidate) <= budget {
					return candidate
				}
				if hi == 0 {
					break
				}
				over := len(candidate) - budget
				step := over
				if step < 16 {
					step = 16
				}
				hi -= step
				if hi < 0 {
					hi = 0
				}
			}
		}
		// Ultra-tight budget fallback: minimal valid ToolCallResult.
		minimal, _ := json.Marshal(mcp.ToolCallResult{
			Content: []mcp.ContentPart{{Type: "text", Text: "[truncated]"}},
			IsError: tr.IsError,
		})
		return minimal
	}

	// Plain JSON fallback.
	fullPreview := string(raw)
	buildPlain := func(previewLen int) json.RawMessage {
		obj := map[string]any{
			"truncated":      true,
			"original_bytes": origLen,
		}
		if spillURI != "" {
			obj["result_uri"] = spillURI
		}
		if previewLen > 0 {
			obj["preview"] = truncateUTF8(fullPreview, previewLen)
		}
		out, _ := json.Marshal(obj)
		return out
	}

	hi := min(budget, len(fullPreview))
	for hi >= 0 {
		candidate := buildPlain(hi)
		if len(candidate) <= budget {
			return candidate
		}
		if hi == 0 {
			break
		}
		over := len(candidate) - budget
		step := over
		if step < 16 {
			step = 16
		}
		hi -= step
		if hi < 0 {
			hi = 0
		}
	}
	minimal, _ := json.Marshal(map[string]any{"truncated": true})
	return minimal
}

func truncateUTF8(s string, maxBytes int) string {
	if maxBytes <= 0 {
		return ""
	}
	if len(s) <= maxBytes {
		return s
	}
	cut := maxBytes
	for cut > 0 && !utf8.RuneStart(s[cut]) {
		cut--
	}
	return s[:cut]
}

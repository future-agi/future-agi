package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/policy"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/redis/go-redis/v9"
)

const (
	resultHandlePrefix       = "mcp://fagi/results/"
	defaultSpillTTL          = 15 * time.Minute
	defaultSpillMaxBytes     = 8 << 20
	maxMemorySpills          = 2048
	maxMemorySpillTotalBytes = 128 << 20 // 128 MiB global in-memory spill cap
	maxSpillOrgBytes         = 16 << 20  // 16 MiB per-org spill cap
	maxSpillOrgEntries       = 64        // 64 active spills per org
	spillIDRandomBytes       = 16        // 128 bits of crypto/rand entropy
	maxProjectionDepth       = 128
)

var errSpillQuotaExceeded = errors.New("mcp result shaper: spill quota exceeded")

type spillRecord struct {
	OrgID          string          `json:"org_id"`
	PrincipalScope string          `json:"principal_scope"`
	EndUser        string          `json:"end_user,omitempty"`
	VirtualServer  string          `json:"virtual_server,omitempty"`
	RunID          string          `json:"run_id,omitempty"`
	Raw            json.RawMessage `json:"raw"`
	ExpiresAt      time.Time       `json:"expires_at"`
}

type spillStore interface {
	Put(ctx context.Context, id string, rec spillRecord, ttl time.Duration) error
	Get(ctx context.Context, id string) (spillRecord, bool, error)
}

type memorySpillEntry struct {
	rec       spillRecord
	sizeBytes int64
}

type memorySpillStore struct {
	mu            sync.RWMutex
	entries       map[string]memorySpillEntry
	totalBytes    int64
	orgBytes      map[string]int64
	orgEntries    map[string]int
	maxEntries    int
	maxTotalBytes int64
	maxOrgEntries int
	maxOrgBytes   int64
	now           func() time.Time
}

func newMemorySpillStore(now func() time.Time) *memorySpillStore {
	if now == nil {
		now = time.Now
	}
	return &memorySpillStore{
		entries:       make(map[string]memorySpillEntry),
		orgBytes:      make(map[string]int64),
		orgEntries:    make(map[string]int),
		maxEntries:    maxMemorySpills,
		maxTotalBytes: maxMemorySpillTotalBytes,
		maxOrgEntries: maxSpillOrgEntries,
		maxOrgBytes:   maxSpillOrgBytes,
		now:           now,
	}
}

func (m *memorySpillStore) deleteLocked(id string) {
	ent, ok := m.entries[id]
	if !ok {
		return
	}
	delete(m.entries, id)
	m.totalBytes -= ent.sizeBytes
	if m.totalBytes < 0 {
		m.totalBytes = 0
	}
	org := ent.rec.OrgID
	m.orgBytes[org] -= ent.sizeBytes
	if m.orgBytes[org] <= 0 {
		delete(m.orgBytes, org)
	}
	m.orgEntries[org]--
	if m.orgEntries[org] <= 0 {
		delete(m.orgEntries, org)
	}
}

func (m *memorySpillStore) pruneExpiredLocked(now time.Time) {
	for k, ent := range m.entries {
		if !ent.rec.ExpiresAt.IsZero() && now.After(ent.rec.ExpiresAt) {
			m.deleteLocked(k)
		}
	}
}

func (m *memorySpillStore) Put(_ context.Context, id string, rec spillRecord, ttl time.Duration) error {
	now := m.now()
	if rec.ExpiresAt.IsZero() {
		rec.ExpiresAt = now.Add(ttl)
	}
	size := int64(len(rec.Raw))
	if size < 0 {
		size = 0
	}

	m.mu.Lock()
	defer m.mu.Unlock()

	// Overwriting an existing ID replaces its prior accounting cleanly.
	if _, exists := m.entries[id]; exists {
		m.deleteLocked(id)
	}

	org := rec.OrgID
	wouldExceed := func() bool {
		return len(m.entries) >= m.maxEntries ||
			m.totalBytes+size > m.maxTotalBytes ||
			m.orgEntries[org] >= m.maxOrgEntries ||
			m.orgBytes[org]+size > m.maxOrgBytes
	}
	if wouldExceed() {
		m.pruneExpiredLocked(now)
	}
	if wouldExceed() {
		return errSpillQuotaExceeded
	}

	m.entries[id] = memorySpillEntry{rec: rec, sizeBytes: size}
	m.totalBytes += size
	m.orgBytes[org] += size
	m.orgEntries[org]++
	return nil
}

func (m *memorySpillStore) Get(_ context.Context, id string) (spillRecord, bool, error) {
	now := m.now()
	m.mu.RLock()
	ent, ok := m.entries[id]
	m.mu.RUnlock()
	if !ok {
		return spillRecord{}, false, nil
	}
	if !ent.rec.ExpiresAt.IsZero() && now.After(ent.rec.ExpiresAt) {
		m.mu.Lock()
		if cur, exists := m.entries[id]; exists && !cur.rec.ExpiresAt.IsZero() && now.After(cur.rec.ExpiresAt) {
			m.deleteLocked(id)
		}
		m.mu.Unlock()
		return spillRecord{}, false, nil
	}
	return ent.rec, true, nil
}

type redisSpillStore struct {
	client        *redisstate.Client
	prefix        string
	maxOrgEntries int
	maxOrgBytes   int64
	now           func() time.Time
}

func newSpillStore(client *redisstate.Client, prefix string) spillStore {
	if client == nil {
		return newMemorySpillStore(nil)
	}
	return newRedisSpillStore(client, prefix, nil)
}

func newRedisSpillStore(client *redisstate.Client, prefix string, now func() time.Time) *redisSpillStore {
	if now == nil {
		now = time.Now
	}
	return &redisSpillStore{
		client:        client,
		prefix:        prefix,
		maxOrgEntries: maxSpillOrgEntries,
		maxOrgBytes:   maxSpillOrgBytes,
		now:           now,
	}
}

func (r *redisSpillStore) key(id string) string {
	return r.prefix + "mcp:v1:spill:" + id
}

func (r *redisSpillStore) orgIndexKey(orgID string) string {
	return r.prefix + "mcp:v1:spill:org:" + orgID
}

func (r *redisSpillStore) Put(ctx context.Context, id string, rec spillRecord, ttl time.Duration) error {
	now := r.now()
	if rec.ExpiresAt.IsZero() {
		rec.ExpiresAt = now.Add(ttl)
	}
	encoded, err := json.Marshal(rec)
	if err != nil {
		return err
	}
	size := int64(len(rec.Raw))
	if size < 0 {
		size = 0
	}
	nowMs := now.UnixMilli()
	expMs := rec.ExpiresAt.UnixMilli()
	orgKey := r.orgIndexKey(rec.OrgID)

	return r.client.Run(func(rdb redis.UniversalClient) error {
		index, err := rdb.HGetAll(ctx, orgKey).Result()
		if err != nil && !errors.Is(err, redis.Nil) {
			return err
		}
		var expired []string
		var activeBytes int64
		activeCount := 0
		for entryID, meta := range index {
			if entryID == id {
				continue
			}
			sz, exp, ok := parseSpillIndexMeta(meta)
			if !ok || nowMs >= exp {
				expired = append(expired, entryID)
				continue
			}
			activeCount++
			activeBytes += sz
		}
		if len(expired) > 0 {
			_ = rdb.HDel(ctx, orgKey, expired...).Err()
		}
		if activeCount >= r.maxOrgEntries || activeBytes+size > r.maxOrgBytes {
			return errSpillQuotaExceeded
		}
		if err := rdb.Set(ctx, r.key(id), encoded, ttl).Err(); err != nil {
			return err
		}
		entryMeta := strconv.FormatInt(size, 10) + ":" + strconv.FormatInt(expMs, 10)
		if err := rdb.HSet(ctx, orgKey, id, entryMeta).Err(); err != nil {
			return err
		}
		indexTTL := ttl + time.Minute
		if curTTL, err := rdb.TTL(ctx, orgKey).Result(); err == nil && curTTL > indexTTL {
			indexTTL = curTTL
		}
		_ = rdb.Expire(ctx, orgKey, indexTTL).Err()
		return nil
	})
}

func parseSpillIndexMeta(meta string) (sizeBytes int64, expMs int64, ok bool) {
	parts := strings.SplitN(meta, ":", 2)
	if len(parts) != 2 {
		return 0, 0, false
	}
	sz, err1 := strconv.ParseInt(parts[0], 10, 64)
	exp, err2 := strconv.ParseInt(parts[1], 10, 64)
	if err1 != nil || err2 != nil || sz < 0 {
		return 0, 0, false
	}
	return sz, exp, true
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

func newSpillID() (string, error) {
	var buf [spillIDRandomBytes]byte
	if _, err := rand.Read(buf[:]); err != nil {
		return "", err
	}
	return hex.EncodeToString(buf[:]), nil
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
		current = projectResult(current, rule.Project)
		projected = true
	}

	if rule.BudgetBytes != nil && *rule.BudgetBytes > 0 && len(current) > *rule.BudgetBytes {
		budget := *rule.BudgetBytes
		if int64(len(current)) <= s.spillMaxBytes {
			id, idErr := newSpillID()
			if idErr != nil {
				slog.Warn("mcp result shaper failed to generate spill id",
					"org_id", cc.Principal.OrgID, "tool", cc.Tool.ExposedName, "error", idErr)
			} else {
				rec := spillRecord{
					OrgID:          cc.Principal.OrgID,
					PrincipalScope: principalScope(cc.Principal),
					EndUser:        spillEndUser(cc),
					VirtualServer:  strings.TrimSpace(cc.VirtualServer),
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

// Read serves a spilled result back to the exact same org, principal (including
// tokenID), end user, virtual server, and run via resources/read on
// mcp://fagi/results/<id>.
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
	if rec.OrgID != cc.Principal.OrgID ||
		rec.PrincipalScope != principalScope(cc.Principal) ||
		rec.EndUser != spillEndUser(cc) ||
		rec.VirtualServer != strings.TrimSpace(cc.VirtualServer) {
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
	return fmt.Sprintf("%d:%s|%d:%s|%d:%s|%d:%s|%d:%s",
		len(p.Kind), string(p.Kind),
		len(p.KeyID), p.KeyID,
		len(p.TokenID), p.TokenID,
		len(p.UserID), p.UserID,
		len(p.ClientID), p.ClientID,
	)
}

func spillEndUser(cc *mcp.CallContext) string {
	if cc == nil {
		return ""
	}
	if eu := strings.TrimSpace(cc.EndUser); eu != "" {
		return eu
	}
	if eu := strings.TrimSpace(cc.EndUserHeader); eu != "" {
		return eu
	}
	return strings.TrimSpace(cc.Agent.EndUser)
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

// projectResult always returns a projected JSON payload when pointers are
// configured. If no pointer matches, it returns an empty projection (never the
// full unprojected result) so unprojected fields cannot leak.
func projectResult(raw json.RawMessage, pointers []string) json.RawMessage {
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var root any
	if err := dec.Decode(&root); err != nil {
		return json.RawMessage(`{}`)
	}

	// If root is an MCP ToolCallResult envelope, project intelligently:
	// 1. Direct top-level pointer match (e.g. /structuredContent/items or /content/0)
	// 2. Else project inside structuredContent if present (and sanitize content blocks)
	// 3. Else project JSON embedded inside text content blocks
	// If nothing matches, return an empty MCP envelope (never leak unprojected text).
	if obj, ok := root.(map[string]any); ok && isMCPToolResultEnvelope(obj) {
		if anyPointerMatches(obj, pointers) {
			if projected, matched := projectValue(obj, pointers); matched {
				if pObj, isMap := projected.(map[string]any); isMap {
					if isErr, exists := obj["isError"]; exists {
						if _, has := pObj["isError"]; !has {
							pObj["isError"] = isErr
						}
					}
				}
				if out, err := json.Marshal(projected); err == nil {
					return out
				}
			}
		}

		if sc, hasSC := obj["structuredContent"]; hasSC && sc != nil {
			outEnv := map[string]any{}
			if isErr, exists := obj["isError"]; exists {
				outEnv["isError"] = isErr
			}
			if projSC, matched := projectValue(sc, pointers); matched {
				outEnv["structuredContent"] = projSC
			} else {
				outEnv["structuredContent"] = emptyProjectionFor(sc)
			}
			if contentArr, hasC := obj["content"].([]any); hasC {
				projBlocks, _ := projectJSONContentBlocks(contentArr, pointers)
				if len(projBlocks) == 0 {
					projBlocks = []any{map[string]any{"type": "text", "text": "{}"}}
				}
				outEnv["content"] = projBlocks
			}
			if out, err := json.Marshal(outEnv); err == nil {
				return out
			}
		}

		if contentArr, hasC := obj["content"].([]any); hasC {
			projBlocks, matched := projectJSONContentBlocks(contentArr, pointers)
			outEnv := map[string]any{}
			if isErr, exists := obj["isError"]; exists {
				outEnv["isError"] = isErr
			}
			if matched && len(projBlocks) > 0 {
				outEnv["content"] = projBlocks
			} else {
				outEnv["content"] = []any{map[string]any{"type": "text", "text": "{}"}}
			}
			if out, err := json.Marshal(outEnv); err == nil {
				return out
			}
		}

		emptyEnv := map[string]any{
			"content": []any{map[string]any{"type": "text", "text": "{}"}},
		}
		if isErr, exists := obj["isError"]; exists {
			emptyEnv["isError"] = isErr
		}
		if out, err := json.Marshal(emptyEnv); err == nil {
			return out
		}
		return json.RawMessage(`{"content":[{"type":"text","text":"{}"}]}`)
	}

	if projected, ok := projectValue(root, pointers); ok {
		if out, err := json.Marshal(projected); err == nil {
			return out
		}
	}
	if out, err := json.Marshal(emptyProjectionFor(root)); err == nil {
		return out
	}
	return json.RawMessage(`{}`)
}

func emptyProjectionFor(v any) any {
	if _, isArr := v.([]any); isArr {
		return []any{}
	}
	return map[string]any{}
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

// projectJSONContentBlocks returns only blocks whose embedded JSON matched at
// least one pointer (projected to those pointers), dropping non-matching text
// or binary blocks so unprojected data cannot leak through untouched blocks.
func projectJSONContentBlocks(blocks []any, pointers []string) ([]any, bool) {
	out := make([]any, 0, len(blocks))
	matchedAny := false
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
			if encoded, err := json.Marshal(proj); err == nil {
				cloned := make(map[string]any, len(part))
				for k, v := range part {
					cloned[k] = v
				}
				cloned["text"] = string(encoded)
				out = append(out, cloned)
				matchedAny = true
			}
		}
	}
	return out, matchedAny
}

func parseJSONPointer(ptr string) ([]string, bool) {
	if ptr == "" {
		return nil, true
	}
	if !strings.HasPrefix(ptr, "/") {
		return nil, false
	}
	rawParts := strings.Split(ptr[1:], "/")
	if len(rawParts) > maxProjectionDepth {
		return nil, false
	}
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

// projNode preserves object vs array container types from the source JSON tree
// while merging multiple RFC 6901 JSON pointers (including "*" array wildcards).
type projNode struct {
	isLeaf bool
	leaf   any
	obj    map[string]*projNode
	arr    map[int]*projNode
}

func (n *projNode) materialize() any {
	if n == nil {
		return nil
	}
	if n.isLeaf {
		return n.leaf
	}
	if n.arr != nil {
		indices := make([]int, 0, len(n.arr))
		for idx := range n.arr {
			indices = append(indices, idx)
		}
		sort.Ints(indices)
		out := make([]any, 0, len(indices))
		for _, idx := range indices {
			out = append(out, n.arr[idx].materialize())
		}
		return out
	}
	out := make(map[string]any, len(n.obj))
	for k, child := range n.obj {
		out[k] = child.materialize()
	}
	return out
}

func projectValue(root any, pointers []string) (any, bool) {
	dst := &projNode{}
	matchedAny := false
	for _, ptr := range pointers {
		tokens, ok := parseJSONPointer(ptr)
		if !ok {
			continue
		}
		if len(tokens) == 0 {
			return root, true
		}
		if projectWalk(root, tokens, dst, 0) {
			matchedAny = true
		}
	}
	if !matchedAny {
		return nil, false
	}
	return dst.materialize(), true
}

func projectWalk(src any, tokens []string, dst *projNode, depth int) bool {
	if depth > maxProjectionDepth {
		return false
	}
	if len(tokens) == 0 {
		dst.isLeaf = true
		dst.leaf = src
		dst.obj = nil
		dst.arr = nil
		return true
	}
	tok := tokens[0]
	rest := tokens[1:]
	switch cur := src.(type) {
	case map[string]any:
		val, exists := cur[tok]
		if !exists {
			return false
		}
		if dst.obj == nil {
			dst.obj = make(map[string]*projNode)
			dst.isLeaf = false
			dst.arr = nil
		}
		child, ok := dst.obj[tok]
		if !ok {
			child = &projNode{}
		}
		if !projectWalk(val, rest, child, depth+1) {
			return false
		}
		dst.obj[tok] = child
		return true
	case []any:
		if tok == "*" {
			anyFound := false
			for idx, elem := range cur {
				child := &projNode{}
				if dst.arr != nil {
					if existing, ok := dst.arr[idx]; ok {
						child = existing
					}
				}
				if projectWalk(elem, rest, child, depth+1) {
					if dst.arr == nil {
						dst.arr = make(map[int]*projNode)
						dst.isLeaf = false
						dst.obj = nil
					}
					dst.arr[idx] = child
					anyFound = true
				}
			}
			return anyFound
		}
		idx, err := strconv.Atoi(tok)
		if err != nil || idx < 0 || idx >= len(cur) {
			return false
		}
		child := &projNode{}
		if dst.arr != nil {
			if existing, ok := dst.arr[idx]; ok {
				child = existing
			}
		}
		if !projectWalk(cur[idx], rest, child, depth+1) {
			return false
		}
		if dst.arr == nil {
			dst.arr = make(map[int]*projNode)
			dst.isLeaf = false
			dst.obj = nil
		}
		dst.arr[idx] = child
		return true
	default:
		return false
	}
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

package accountpool

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

func TestW22_OAuthOnlyEnforcement(t *testing.T) {
	vault, _ := NewVault("0123456789abcdef0123456789abcdef")
	store, _ := NewFileStore("")
	mgr, err := NewManager(vault, store, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	admin := Caller{WorkspaceID: "ws-oauth-only", UserID: "admin-1", IsAdmin: true}
	h := NewHTTPHandler(mgr, func(_ *http.Request) (Caller, error) { return admin, nil })

	// 1. Reject auth_type=api_key, omitted auth_type, and api_key field with HTTP 400 oauth_only_required.
	for _, tc := range []struct {
		name string
		body string
	}{
		{"explicit_api_key", `{"provider":"openai","auth_type":"api_key","api_key":"sk-nope-123456"}`},
		{"omitted_auth_type", `{"provider":"openai","oauth_access_token":"oa-tok-123456"}`},
		{"api_key_with_oauth_type", `{"provider":"openai","auth_type":"oauth2","api_key":"sk-nope-123456","oauth_access_token":"oa-tok-123456"}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rec := httptest.NewRecorder()
			h.CreateAccount(rec, httptest.NewRequest(http.MethodPost, "/v1/account-pools", strings.NewReader(tc.body)))
			if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "oauth_only_required") {
				t.Fatalf("%s: got HTTP %d body=%s, want 400 oauth_only_required", tc.name, rec.Code, rec.Body.String())
			}
		})
	}

	// 2. OAuth2 account succeeds.
	created, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider:         "xai",
		Label:            "xAI Subscription",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "oa-valid-token-123456",
		Models:           []string{"grok-4"},
	})
	if err != nil {
		t.Fatalf("CreateAccount oauth2: %v", err)
	}

	// 3. PATCH api_key is rejected with 400 oauth_only_required.
	recPatch := httptest.NewRecorder()
	h.UpdateAccount(recPatch, httptest.NewRequest(http.MethodPatch, "/v1/account-pools/"+created.ID, strings.NewReader(`{"api_key":"sk-bad-rotate"}`)))
	if recPatch.Code != http.StatusBadRequest || !strings.Contains(recPatch.Body.String(), "oauth_only_required") {
		t.Fatalf("PATCH api_key: got HTTP %d body=%s, want 400 oauth_only_required", recPatch.Code, recPatch.Body.String())
	}

	// 4. Legacy api_key records in store are never surfaced in ListAccounts, ListPoolModels, or HealthSummary.
	_ = store.Put(&Account{
		ID:          "pool_legacy_apikey",
		WorkspaceID: admin.WorkspaceID,
		OwnerUserID: admin.UserID,
		Provider:    "openai",
		Label:       "Legacy API Key",
		AuthType:    AuthTypeAPIKey,
		Scope:       ScopeWorkspacePool,
		Models:      []string{"legacy-model-hidden"},
	})
	accts, err := mgr.ListAccounts(admin)
	if err != nil || len(accts) != 1 || accts[0].ID != created.ID {
		t.Fatalf("ListAccounts surfaced legacy api_key account: %+v (err=%v)", accts, err)
	}
	models, err := mgr.ListPoolModels(admin)
	if err != nil {
		t.Fatalf("ListPoolModels: %v", err)
	}
	for _, m := range models {
		if m.ID == "legacy-model-hidden" {
			t.Fatalf("ListPoolModels leaked legacy api_key model: %+v", m)
		}
	}
	health, err := mgr.HealthSummary(admin)
	if err != nil || health.TotalAccounts != 1 {
		t.Fatalf("HealthSummary counted legacy api_key account: %+v (err=%v)", health, err)
	}
}

func TestW22_FileStoreV2DurabilityAcrossRestart(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })

	tokenSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"access_token":  "oa_exchanged_after_restart_9999",
			"refresh_token": "oa_refresh_after_restart_8888",
			"expires_in":    3600,
		})
	}))
	defer tokenSrv.Close()

	dir := t.TempDir()
	path := filepath.Join(dir, "pool-v2.json")
	vault, _ := NewVault("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")

	// Pod 1: configure policy (fallback_to_byok=false), save OAuth client config, start OAuth PKCE flow.
	store1, err := NewFileStore(path)
	if err != nil {
		t.Fatalf("NewFileStore #1: %v", err)
	}
	oauth1 := NewOAuthManager(tokenSrv.Client())
	oauth1.RegisterProvider(OAuthProviderSpec{
		ID:             "google-oauth",
		DisplayName:    "Google OAuth2",
		TargetProvider: "google",
		AuthURL:        tokenSrv.URL + "/authorize",
		TokenURL:       tokenSrv.URL + "/token",
		DefaultScopes:  []string{"openid"},
		SupportsPKCE:   true,
	})
	mgr1, err := NewManager(vault, store1, oauth1, nil)
	if err != nil {
		t.Fatalf("NewManager #1: %v", err)
	}
	admin := Caller{WorkspaceID: "ws-durable", UserID: "u-admin", IsAdmin: true}
	otherUser := Caller{WorkspaceID: "ws-durable", UserID: "u-bob", IsAdmin: false}

	fb := false
	strat := StrategyRoundRobin
	if _, err := mgr1.UpdatePolicy(admin, UpdatePolicyRequest{
		Strategy:       &strat,
		FallbackToBYOK: &fb,
	}); err != nil {
		t.Fatalf("UpdatePolicy: %v", err)
	}
	clientSecret := "super-secret-oauth-client-secret-7777"
	if _, err := mgr1.SaveOAuthClientConfig(admin, OAuthClientConfigRequest{
		Provider:     "google",
		ClientID:     "cid-persisted-123",
		ClientSecret: clientSecret,
		RedirectURI:  "http://localhost:3000/callback",
	}); err != nil {
		t.Fatalf("SaveOAuthClientConfig: %v", err)
	}
	startResp, err := mgr1.StartOAuthAuthorization(admin, OAuthStartRequest{
		Provider: "google",
		Label:    "Restart-Survived Google",
		Scope:    ScopeWorkspacePool,
	})
	if err != nil {
		t.Fatalf("StartOAuthAuthorization: %v", err)
	}

	// Verify disk file never stores plaintext client_secret or PKCE verifier.
	diskBytes, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("ReadFile: %v", err)
	}
	if strings.Contains(string(diskBytes), clientSecret) {
		t.Fatalf("client_secret leaked in plaintext on disk!")
	}

	// Pod 2 (simulated restart from same disk file):
	store2, err := NewFileStore(path)
	if err != nil {
		t.Fatalf("NewFileStore #2: %v", err)
	}
	oauth2 := NewOAuthManager(tokenSrv.Client())
	oauth2.RegisterProvider(OAuthProviderSpec{
		ID:             "google-oauth",
		DisplayName:    "Google OAuth2",
		TargetProvider: "google",
		AuthURL:        tokenSrv.URL + "/authorize",
		TokenURL:       tokenSrv.URL + "/token",
		DefaultScopes:  []string{"openid"},
		SupportsPKCE:   true,
	})
	mgr2, err := NewManager(vault, store2, oauth2, nil)
	if err != nil {
		t.Fatalf("NewManager #2: %v", err)
	}

	// Policy MUST survive restart.
	gotPol := mgr2.GetPolicy(admin.WorkspaceID)
	if gotPol.FallbackToBYOK != false || gotPol.Strategy != StrategyRoundRobin {
		t.Fatalf("policy did not survive restart: %+v", gotPol)
	}
	// OAuth client config MUST survive restart.
	cfgs, err := mgr2.ListOAuthClientConfigs(admin)
	if err != nil || len(cfgs) != 1 || cfgs[0].ClientID != "cid-persisted-123" || !cfgs[0].HasClientSecret {
		t.Fatalf("oauth client config did not survive restart: %+v (err=%v)", cfgs, err)
	}
	// Another user MUST NOT hijack pending state after restart, and legitimate state MUST remain consumable.
	if _, _, err := mgr2.OAuth().ConsumeAndExchange(context.Background(), otherUser, startResp.State, "code-1"); !errors.Is(err, ErrForbidden) {
		t.Fatalf("cross-user hijack after restart got err=%v, want ErrForbidden", err)
	}
	pending, mat, err := mgr2.OAuth().ConsumeAndExchange(context.Background(), admin, startResp.State, "code-1")
	if err != nil {
		t.Fatalf("ConsumeAndExchange after restart failed: %v", err)
	}
	if mat.AccessToken != "oa_exchanged_after_restart_9999" || pending.ClientID != "cid-persisted-123" {
		t.Fatalf("unexpected exchanged result after restart: pending=%+v mat=%+v", pending, mat)
	}
}

// fakeRedisClient is a lightweight in-process redis.UniversalClient implementing
// only the hash, string, sorted-set, and script commands used by RedisStore so
// cross-pod RedisStore behavior is verified deterministically in unit tests.
type fakeRedisClient struct {
	redis.UniversalClient
	mu     sync.Mutex
	hashes map[string]map[string]string
	sets   map[string]map[string]struct{}
	kv     map[string]fakeKVEntry
	zsets  map[string]map[string]float64
}

type fakeKVEntry struct {
	val    string
	expiry time.Time
}

func newFakeRedisClient() *fakeRedisClient {
	return &fakeRedisClient{
		hashes: make(map[string]map[string]string),
		sets:   make(map[string]map[string]struct{}),
		kv:     make(map[string]fakeKVEntry),
		zsets:  make(map[string]map[string]float64),
	}
}

func (f *fakeRedisClient) HLen(ctx context.Context, key string) *redis.IntCmd {
	f.mu.Lock()
	defer f.mu.Unlock()
	return redis.NewIntResult(int64(len(f.hashes[key])), nil)
}

func (f *fakeRedisClient) SAdd(ctx context.Context, key string, members ...interface{}) *redis.IntCmd {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.sets[key] == nil {
		f.sets[key] = make(map[string]struct{})
	}
	var added int64
	for _, m := range members {
		s := stringVal(m)
		if _, ok := f.sets[key][s]; !ok {
			f.sets[key][s] = struct{}{}
			added++
		}
	}
	return redis.NewIntResult(added, nil)
}

func (f *fakeRedisClient) SRem(ctx context.Context, key string, members ...interface{}) *redis.IntCmd {
	f.mu.Lock()
	defer f.mu.Unlock()
	var removed int64
	for _, m := range members {
		s := stringVal(m)
		if _, ok := f.sets[key][s]; ok {
			delete(f.sets[key], s)
			removed++
		}
	}
	return redis.NewIntResult(removed, nil)
}

func (f *fakeRedisClient) SCard(ctx context.Context, key string) *redis.IntCmd {
	f.mu.Lock()
	defer f.mu.Unlock()
	return redis.NewIntResult(int64(len(f.sets[key])), nil)
}

func (f *fakeRedisClient) HGetAll(ctx context.Context, key string) *redis.MapStringStringCmd {
	f.mu.Lock()
	defer f.mu.Unlock()
	out := make(map[string]string, len(f.hashes[key]))
	for k, v := range f.hashes[key] {
		out[k] = v
	}
	return redis.NewMapStringStringResult(out, nil)
}

func (f *fakeRedisClient) HGet(ctx context.Context, key, field string) *redis.StringCmd {
	f.mu.Lock()
	defer f.mu.Unlock()
	v, ok := f.hashes[key][field]
	if !ok {
		return redis.NewStringResult("", redis.Nil)
	}
	return redis.NewStringResult(v, nil)
}

func (f *fakeRedisClient) HSet(ctx context.Context, key string, values ...interface{}) *redis.IntCmd {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.hashes[key] == nil {
		f.hashes[key] = make(map[string]string)
	}
	added := int64(0)
	for i := 0; i+1 < len(values); i += 2 {
		field := values[i].(string)
		val := stringVal(values[i+1])
		if _, exists := f.hashes[key][field]; !exists {
			added++
		}
		f.hashes[key][field] = val
	}
	return redis.NewIntResult(added, nil)
}

func stringVal(v any) string {
	switch x := v.(type) {
	case string:
		return x
	case []byte:
		return string(x)
	default:
		b, _ := json.Marshal(x)
		return string(b)
	}
}

func (f *fakeRedisClient) HDel(ctx context.Context, key string, fields ...string) *redis.IntCmd {
	f.mu.Lock()
	defer f.mu.Unlock()
	var n int64
	for _, field := range fields {
		if _, ok := f.hashes[key][field]; ok {
			delete(f.hashes[key], field)
			n++
		}
	}
	return redis.NewIntResult(n, nil)
}

func (f *fakeRedisClient) Set(ctx context.Context, key string, value interface{}, expiration time.Duration) *redis.StatusCmd {
	f.mu.Lock()
	defer f.mu.Unlock()
	var exp time.Time
	if expiration > 0 {
		exp = time.Now().Add(expiration)
	}
	f.kv[key] = fakeKVEntry{val: stringVal(value), expiry: exp}
	return redis.NewStatusResult("OK", nil)
}

func (f *fakeRedisClient) Get(ctx context.Context, key string) *redis.StringCmd {
	f.mu.Lock()
	defer f.mu.Unlock()
	e, ok := f.kv[key]
	if !ok || (!e.expiry.IsZero() && time.Now().After(e.expiry)) {
		delete(f.kv, key)
		return redis.NewStringResult("", redis.Nil)
	}
	return redis.NewStringResult(e.val, nil)
}

func (f *fakeRedisClient) Del(ctx context.Context, keys ...string) *redis.IntCmd {
	f.mu.Lock()
	defer f.mu.Unlock()
	var n int64
	for _, k := range keys {
		if _, ok := f.kv[k]; ok {
			delete(f.kv, k)
			n++
		}
	}
	return redis.NewIntResult(n, nil)
}

func (f *fakeRedisClient) ZAdd(ctx context.Context, key string, members ...redis.Z) *redis.IntCmd {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.zsets[key] == nil {
		f.zsets[key] = make(map[string]float64)
	}
	for _, m := range members {
		f.zsets[key][stringVal(m.Member)] = m.Score
	}
	return redis.NewIntResult(int64(len(members)), nil)
}

func (f *fakeRedisClient) ZRem(ctx context.Context, key string, members ...interface{}) *redis.IntCmd {
	f.mu.Lock()
	defer f.mu.Unlock()
	var n int64
	for _, m := range members {
		ms := stringVal(m)
		if _, ok := f.zsets[key][ms]; ok {
			delete(f.zsets[key], ms)
			n++
		}
	}
	return redis.NewIntResult(n, nil)
}

func (f *fakeRedisClient) ZRangeByScore(ctx context.Context, key string, opt *redis.ZRangeBy) *redis.StringSliceCmd {
	f.mu.Lock()
	defer f.mu.Unlock()
	var out []string
	minV := -1e308
	maxV := 1e308
	if opt != nil {
		if opt.Min != "" && opt.Min != "-inf" {
			minV, _ = strconv.ParseFloat(opt.Min, 64)
		}
		if opt.Max != "" && opt.Max != "+inf" {
			maxV, _ = strconv.ParseFloat(opt.Max, 64)
		}
	}
	for member, score := range f.zsets[key] {
		if score >= minV && score <= maxV {
			out = append(out, member)
		}
	}
	return redis.NewStringSliceResult(out, nil)
}

func (f *fakeRedisClient) ZRemRangeByScore(ctx context.Context, key, minStr, maxStr string) *redis.IntCmd {
	f.mu.Lock()
	defer f.mu.Unlock()
	minV := -1e308
	maxV := 1e308
	if minStr != "" && minStr != "-inf" {
		minV, _ = strconv.ParseFloat(minStr, 64)
	}
	if maxStr != "" && maxStr != "+inf" {
		maxV, _ = strconv.ParseFloat(maxStr, 64)
	}
	var removed int64
	for member, score := range f.zsets[key] {
		if score >= minV && score <= maxV {
			delete(f.zsets[key], member)
			removed++
		}
	}
	return redis.NewIntResult(removed, nil)
}

func (f *fakeRedisClient) ZRange(ctx context.Context, key string, start, stop int64) *redis.StringSliceCmd {
	f.mu.Lock()
	defer f.mu.Unlock()
	out := make([]string, 0, len(f.zsets[key]))
	for member := range f.zsets[key] {
		out = append(out, member)
	}
	return redis.NewStringSliceResult(out, nil)
}

func (f *fakeRedisClient) MGet(ctx context.Context, keys ...string) *redis.SliceCmd {
	f.mu.Lock()
	defer f.mu.Unlock()
	out := make([]any, len(keys))
	now := time.Now()
	for i, k := range keys {
		if e, ok := f.kv[k]; ok && (e.expiry.IsZero() || !now.After(e.expiry)) {
			out[i] = e.val
		}
	}
	return redis.NewSliceResult(out, nil)
}

type fakeRedisPipeliner struct {
	redis.Pipeliner
	f *fakeRedisClient
}

func (p *fakeRedisPipeliner) Set(ctx context.Context, key string, value interface{}, expiration time.Duration) *redis.StatusCmd {
	return p.f.Set(ctx, key, value, expiration)
}

func (p *fakeRedisPipeliner) ZAdd(ctx context.Context, key string, members ...redis.Z) *redis.IntCmd {
	return p.f.ZAdd(ctx, key, members...)
}

func (p *fakeRedisPipeliner) HSet(ctx context.Context, key string, values ...interface{}) *redis.IntCmd {
	return p.f.HSet(ctx, key, values...)
}

func (p *fakeRedisPipeliner) HDel(ctx context.Context, key string, fields ...string) *redis.IntCmd {
	return p.f.HDel(ctx, key, fields...)
}

func (p *fakeRedisPipeliner) SAdd(ctx context.Context, key string, members ...interface{}) *redis.IntCmd {
	return p.f.SAdd(ctx, key, members...)
}

func (p *fakeRedisPipeliner) SRem(ctx context.Context, key string, members ...interface{}) *redis.IntCmd {
	return p.f.SRem(ctx, key, members...)
}

func (f *fakeRedisClient) TxPipelined(ctx context.Context, fn func(redis.Pipeliner) error) ([]redis.Cmder, error) {
	if err := fn(&fakeRedisPipeliner{f: f}); err != nil {
		return nil, err
	}
	return nil, nil
}

func (f *fakeRedisClient) EvalSha(ctx context.Context, sha1 string, keys []string, args ...interface{}) *redis.Cmd {
	return f.Eval(ctx, sha1, keys, args...)
}

func (f *fakeRedisClient) SMembers(ctx context.Context, key string) *redis.StringSliceCmd {
	f.mu.Lock()
	defer f.mu.Unlock()
	out := make([]string, 0, len(f.sets[key]))
	for m := range f.sets[key] {
		out = append(out, m)
	}
	return redis.NewStringSliceResult(out, nil)
}

func (f *fakeRedisClient) SetNX(ctx context.Context, key string, value interface{}, expiration time.Duration) *redis.BoolCmd {
	f.mu.Lock()
	defer f.mu.Unlock()
	now := time.Now()
	if e, ok := f.kv[key]; ok && (e.expiry.IsZero() || !now.After(e.expiry)) {
		return redis.NewBoolResult(false, nil)
	}
	var exp time.Time
	if expiration > 0 {
		exp = now.Add(expiration)
	}
	f.kv[key] = fakeKVEntry{val: stringVal(value), expiry: exp}
	return redis.NewBoolResult(true, nil)
}

func (f *fakeRedisClient) Eval(ctx context.Context, script string, keys []string, args ...interface{}) *redis.Cmd {
	f.mu.Lock()
	defer f.mu.Unlock()
	if len(keys) == 7 {
		// Emulate putAccountWithLimitsLua atomically.
		wsHash, idxHash, wsSet, wsUnv, userUnv, globalUnv, legacyHash := keys[0], keys[1], keys[2], keys[3], keys[4], keys[5], keys[6]
		acctID := stringVal(args[0])
		wsID := stringVal(args[1])
		raw := stringVal(args[2])
		isVerified := stringVal(args[3]) == "1"
		hasOwner := stringVal(args[4]) == "1"
		maxPerWs, _ := strconv.Atoi(stringVal(args[5]))
		maxGlobal, _ := strconv.Atoi(stringVal(args[6]))
		maxUnvPerWs, _ := strconv.Atoi(stringVal(args[7]))
		maxUnvPerUser, _ := strconv.Atoi(stringVal(args[8]))
		maxUnvGlobal, _ := strconv.Atoi(stringVal(args[9]))
		_, exists := f.hashes[wsHash][acctID]
		if !exists {
			if maxPerWs > 0 && len(f.hashes[wsHash]) >= maxPerWs {
				return redis.NewCmdResult([]any{"quota", "workspace"}, nil)
			}
			if !isVerified {
				if maxUnvPerWs > 0 && len(f.sets[wsUnv]) >= maxUnvPerWs {
					return redis.NewCmdResult([]any{"quota", "workspace_unverified"}, nil)
				}
				if hasOwner && maxUnvPerUser > 0 && len(f.sets[userUnv]) >= maxUnvPerUser {
					return redis.NewCmdResult([]any{"quota", "user_unverified"}, nil)
				}
				if maxUnvGlobal > 0 && len(f.sets[globalUnv]) >= maxUnvGlobal {
					return redis.NewCmdResult([]any{"quota", "global_unverified"}, nil)
				}
			}
			if maxGlobal > 0 && len(f.hashes[idxHash]) >= maxGlobal {
				return redis.NewCmdResult([]any{"quota", "global"}, nil)
			}
		}
		if f.hashes[wsHash] == nil {
			f.hashes[wsHash] = make(map[string]string)
		}
		if f.hashes[idxHash] == nil {
			f.hashes[idxHash] = make(map[string]string)
		}
		f.hashes[wsHash][acctID] = raw
		f.hashes[idxHash][acctID] = wsID
		if f.sets[wsSet] == nil {
			f.sets[wsSet] = make(map[string]struct{})
		}
		f.sets[wsSet][wsID] = struct{}{}
		for _, sk := range []string{wsUnv, userUnv, globalUnv} {
			if f.sets[sk] == nil {
				f.sets[sk] = make(map[string]struct{})
			}
		}
		if isVerified {
			delete(f.sets[wsUnv], acctID)
			if hasOwner {
				delete(f.sets[userUnv], acctID)
			}
			delete(f.sets[globalUnv], acctID)
		} else {
			f.sets[wsUnv][acctID] = struct{}{}
			if hasOwner {
				f.sets[userUnv][acctID] = struct{}{}
			}
			f.sets[globalUnv][acctID] = struct{}{}
		}
		delete(f.hashes[legacyHash], acctID)
		return redis.NewCmdResult([]any{"ok", ""}, nil)
	}
	if len(keys) == 1 {
		// Emulate updatePendingIfExistsLua atomically while preserving expiry (KEEPTTL).
		pendingKey := keys[0]
		e, ok := f.kv[pendingKey]
		if !ok || (!e.expiry.IsZero() && time.Now().After(e.expiry)) {
			delete(f.kv, pendingKey)
			return redis.NewCmdResult(int64(0), nil)
		}
		e.val = stringVal(args[0])
		f.kv[pendingKey] = e
		return redis.NewCmdResult(int64(1), nil)
	}
	// Emulate consumePendingLua atomically.
	pendingKey := keys[0]
	indexKey := keys[1]
	wantWS := stringVal(args[0])
	wantUser := stringVal(args[1])
	state := stringVal(args[2])

	e, ok := f.kv[pendingKey]
	if !ok || (!e.expiry.IsZero() && time.Now().After(e.expiry)) {
		delete(f.kv, pendingKey)
		delete(f.zsets[indexKey], state)
		return redis.NewCmdResult([]any{"missing", ""}, nil)
	}
	var obj StoredPendingOAuth
	_ = json.Unmarshal([]byte(e.val), &obj)
	if obj.WorkspaceID != wantWS || (obj.OwnerUserID != "" && obj.OwnerUserID != wantUser) {
		return redis.NewCmdResult([]any{"forbidden", ""}, nil)
	}
	isPeek := script == peekPendingLua.Hash() || (strings.Contains(script, "GET") && !strings.Contains(script, "DEL"))
	if !isPeek {
		delete(f.kv, pendingKey)
		delete(f.zsets[indexKey], state)
	}
	return redis.NewCmdResult([]any{"ok", e.val}, nil)
}

func TestW22_RedisStoreCrossPodSharedState(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })

	tokenSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"access_token": "oa_pod_b_exchanged_1234",
			"expires_in":   3600,
		})
	}))
	defer tokenSrv.Close()

	rdb := newFakeRedisClient()
	vault, _ := NewVault("abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789")

	storeA, err := NewRedisStore(rdb, "test:pool:")
	if err != nil {
		t.Fatalf("NewRedisStore A: %v", err)
	}
	storeB, err := NewRedisStore(rdb, "test:pool:")
	if err != nil {
		t.Fatalf("NewRedisStore B: %v", err)
	}

	makePod := func(st Store) *Manager {
		om := NewOAuthManager(tokenSrv.Client())
		om.RegisterProvider(OAuthProviderSpec{
			ID:             "google-oauth",
			DisplayName:    "Google OAuth",
			TargetProvider: "google",
			AuthURL:        tokenSrv.URL + "/auth",
			TokenURL:       tokenSrv.URL + "/token",
			DefaultScopes:  []string{"openid"},
			SupportsPKCE:   true,
		})
		m, err := NewManager(vault, st, om, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		return m
	}

	podA := makePod(storeA)
	podB := makePod(storeB)

	admin := Caller{WorkspaceID: "ws-k8s", UserID: "alice", IsAdmin: true}
	bob := Caller{WorkspaceID: "ws-k8s", UserID: "bob", IsAdmin: false}

	// Pod A updates policy and OAuth client config, then starts OAuth PKCE flow.
	fb := false
	if _, err := podA.UpdatePolicy(admin, UpdatePolicyRequest{FallbackToBYOK: &fb}); err != nil {
		t.Fatalf("Pod A UpdatePolicy: %v", err)
	}
	if _, err := podA.SaveOAuthClientConfig(admin, OAuthClientConfigRequest{
		Provider:     "google",
		ClientID:     "google-cid-pod-a",
		ClientSecret: "google-secret-pod-a",
		RedirectURI:  "http://127.0.0.1:4300/cb",
	}); err != nil {
		t.Fatalf("Pod A SaveOAuthClientConfig: %v", err)
	}
	startResp, err := podA.StartOAuthAuthorization(admin, OAuthStartRequest{
		Provider: "google",
		Scope:    ScopeWorkspacePool,
	})
	if err != nil {
		t.Fatalf("Pod A StartOAuth: %v", err)
	}

	// Pod B immediately sees Pod A's policy and client config.
	if polB := podB.GetPolicy(admin.WorkspaceID); polB.FallbackToBYOK != false {
		t.Fatalf("Pod B did not see Pod A's policy update: %+v", polB)
	}
	cfgsB, err := podB.ListOAuthClientConfigs(admin)
	if err != nil || len(cfgsB) != 1 || cfgsB[0].ClientID != "google-cid-pod-a" {
		t.Fatalf("Pod B did not see Pod A's OAuth client config: %+v (err=%v)", cfgsB, err)
	}

	// Cross-user hijack on Pod B fails closed without deleting state.
	if _, _, err := podB.OAuth().ConsumeAndExchange(context.Background(), bob, startResp.State, "code-abc"); !errors.Is(err, ErrForbidden) {
		t.Fatalf("Pod B cross-user hijack got %v, want ErrForbidden", err)
	}

	// Legitimate owner completes exchange on Pod B (start-on-A -> exchange-on-B).
	pending, mat, err := podB.OAuth().ConsumeAndExchange(context.Background(), admin, startResp.State, "code-abc")
	if err != nil {
		t.Fatalf("Pod B ConsumeAndExchange failed: %v", err)
	}
	createdB, err := podB.CreateAccountFromOAuth(pending, mat)
	if err != nil {
		t.Fatalf("Pod B CreateAccountFromOAuth: %v", err)
	}

	// Pod A immediately sees the account created on Pod B.
	acctsA, err := podA.ListAccounts(admin)
	if err != nil || len(acctsA) != 1 || acctsA[0].ID != createdB.ID {
		t.Fatalf("Pod A did not see account created on Pod B: %+v (err=%v)", acctsA, err)
	}
}

func TestW22_RealModelRefreshHonestReportingAndTicker(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })

	var anthHits atomic.Int32
	var googleHits atomic.Int32
	anthSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		anthHits.Add(1)
		if r.URL.Path != "/models" {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"data":[{"id":"claude-opus-5-5"},{"id":"claude-sonnet-5-5"}]}`))
	}))
	defer anthSrv.Close()

	failingGoogleSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		googleHits.Add(1)
		w.WriteHeader(http.StatusUnauthorized)
		_, _ = w.Write([]byte(`{"error":"invalid token"}`))
	}))
	defer failingGoogleSrv.Close()

	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Stop()
	mgr.refreshClient = anthSrv.Client()
	mgr.providerBaseOverrides = map[string]string{
		"xai":          anthSrv.URL,
		"google":       failingGoogleSrv.URL,
		"openai-codex": failingGoogleSrv.URL,
	}

	admin := Caller{WorkspaceID: "ws-refresh", UserID: "alice", IsAdmin: true}

	// 1. Create xAI (default unverified models), Google (will 401), OpenAI Codex (will 401) and GitHub (has no list).
	anthAcct, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider:         "xai",
		Label:            "xAI OAuth",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "oa-xai-valid-1234",
	})
	if err != nil {
		t.Fatalf("CreateAccount anthropic: %v", err)
	}
	googleAcct, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider:         "google",
		Label:            "Gemini Expired OAuth",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "oa-google-bad-5678",
	})
	if err != nil {
		t.Fatalf("CreateAccount google: %v", err)
	}
	codexAcct, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider:         "openai",
		Label:            "Codex ChatGPT Plus",
		AuthType:         AuthTypeOAuth2,
		OAuthProvider:    "openai-codex",
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "oa-codex-static-9999",
	})
	if err != nil {
		t.Fatalf("CreateAccount codex: %v", err)
	}
	if _, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider: "github-models", AuthType: AuthTypeOAuth2, Scope: ScopeWorkspacePool, OAuthAccessToken: "oa-github-static-1111",
	}); err != nil {
		t.Fatalf("CreateAccount github: %v", err)
	}

	// RefreshModels MUST report:
	// - live_synced == 1 (ONLY Anthropic, NOT GitHub static models, NOT failing Google and Codex!)
	// - live_failed == 2 (Google and Codex HTTP 401)
	// - static_fallback_count > 0 (GitHub models)
	// - connected_provider_count == 4 (NOT 16!)
	// - LastRefreshedAt != nil (because Anthropic succeeded live)
	res, err := mgr.RefreshModels(context.Background(), admin)
	if err != nil {
		t.Fatalf("RefreshModels: %v", err)
	}
	if res.LiveSynced != 1 || res.LiveFailed != 2 || res.ConnectedProviderCount != 4 || res.StaticFallbackCount == 0 || res.LastRefreshedAt == nil {
		t.Fatalf("RefreshModels dishonest counts: %+v", res)
	}
	if len(res.Errors) != 2 {
		t.Fatalf("expected the Google and Codex errors, got %+v", res.Errors)
	}
	for i, id := range []string{googleAcct.ID, codexAcct.ID} {
		if res.Errors[i].AccountID != id || !strings.Contains(res.Errors[i].Error, "HTTP 401") {
			t.Fatalf("expected a sanitized 401 error of %s, got %+v", id, res.Errors[i])
		}
	}

	// Anthropic's unverified default models MUST be replaced by live response (dropping old defaults).
	anthView, _ := mgr.GetAccount(admin, anthAcct.ID)
	if !anthView.ModelsVerified || anthView.LastModelsSyncAt == nil || len(anthView.Models) != 2 || anthView.Models[0] != "claude-opus-5-5" {
		t.Fatalf("Anthropic account models not replaced cleanly: %+v", anthView)
	}
	// Google account MUST retain last sync error.
	googleView, _ := mgr.GetAccount(admin, googleAcct.ID)
	if googleView.ModelsVerified || !strings.Contains(googleView.LastModelsSyncError, "HTTP 401") {
		t.Fatalf("Google account sync error missing: %+v", googleView)
	}
	// Codex account MUST remain ModelsVerified=false and say why.
	codexView, _ := mgr.GetAccount(admin, codexAcct.ID)
	if codexView.ModelsVerified || !strings.Contains(codexView.LastModelsSyncError, "HTTP 401") {
		t.Fatalf("a refused Codex account must not be verified and must keep its error: %+v", codexView)
	}

	// 2. Workspace with ONLY failing account MUST keep LastRefreshedAt == nil (never fake success!).
	failCaller := Caller{WorkspaceID: "ws-fail-only", UserID: "bob", IsAdmin: true}
	_, _ = mgr.CreateAccount(failCaller, CreateAccountRequest{
		Provider:         "google",
		Label:            "Only Failing",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "oa-bad-only-1111",
	})
	failRes, err := mgr.RefreshModels(context.Background(), failCaller)
	if err != nil {
		t.Fatalf("failCaller RefreshModels: %v", err)
	}
	if failRes.LastRefreshedAt != nil || failRes.LiveSynced != 0 || failRes.LiveFailed != 1 {
		t.Fatalf("failing-only refresh must keep LastRefreshedAt nil, got %+v", failRes)
	}

	// 3. Background StartModelRefreshTicker MUST issue real outbound /models requests (not timestamp-only).
	beforeHits := anthHits.Load()
	tickerCtx, cancel := context.WithCancel(context.Background())
	mgr.StartModelRefreshTicker(tickerCtx, 25*time.Millisecond)
	deadline := time.Now().Add(500 * time.Millisecond)
	for time.Now().Before(deadline) && anthHits.Load() <= beforeHits {
		time.Sleep(15 * time.Millisecond)
	}
	cancel()
	if anthHits.Load() <= beforeHits {
		t.Fatalf("StartModelRefreshTicker did not issue real outbound /models fetch (hits stayed at %d)", beforeHits)
	}
}

func TestW22_RFC8252LoopbackRedirectAcceptedWhilePrivateLANRejected(t *testing.T) {
	allowInsecureLoopbackForTest.Store(false)
	if !isSafeOAuthRedirectURI("http://localhost:3000/dashboard/gateway/accounts") {
		t.Fatalf("expected localhost HTTP redirect_uri to be accepted per RFC 8252")
	}
	if !isSafeOAuthRedirectURI("http://127.0.0.1:4300/agentcc/account-pools/oauth/callback") {
		t.Fatalf("expected 127.0.0.1 HTTP redirect_uri to be accepted per RFC 8252")
	}
	for _, bad := range []string{
		"http://169.254.169.254/latest/meta-data",
		"https://10.0.0.1/callback",
		"http://app.example.com/callback",
		"https://user:pass@app.example.com/callback",
	} {
		if isSafeOAuthRedirectURI(bad) {
			t.Fatalf("unsafe redirect_uri %q was accepted!", bad)
		}
	}
	// Ensure token_url/auth_url still reject loopback in production.
	if isSafeOAuthURL("http://localhost:3000/token") {
		t.Fatalf("isSafeOAuthURL must still reject loopback token_url in prod")
	}
}

func TestOpenRouterPKCEStartEmbedsStateInCallbackURLWithoutClientID(t *testing.T) {
	allowInsecureLoopbackForTest.Store(false)
	mgr := NewOAuthManager(nil)
	caller := Caller{WorkspaceID: "ws-1", UserID: "u-1", IsAdmin: true}
	resp, err := mgr.StartAuthorization(caller, OAuthStartRequest{
		Provider:    "openrouter-oauth",
		Scope:       ScopePersonal,
		RedirectURI: "http://127.0.0.1:3000/dashboard/gateway/accounts",
	})
	if err != nil {
		t.Fatalf("StartAuthorization openrouter-oauth failed: %v", err)
	}
	authURL, err := url.Parse(resp.AuthorizationURL)
	if err != nil {
		t.Fatalf("parse authorization_url: %v", err)
	}
	if authURL.Query().Get("client_id") != "" {
		t.Fatalf("openrouter-oauth must not include client_id in authorize URL: %s", resp.AuthorizationURL)
	}
	if authURL.Query().Get("code_challenge_method") != "S256" {
		t.Fatalf("missing S256 code_challenge_method in %s", resp.AuthorizationURL)
	}
	cbRaw := authURL.Query().Get("callback_url")
	cbURL, err := url.Parse(cbRaw)
	if err != nil {
		t.Fatalf("parse callback_url %q: %v", cbRaw, err)
	}
	if cbURL.Query().Get("state") != resp.State {
		t.Fatalf("callback_url state=%q, want %q", cbURL.Query().Get("state"), resp.State)
	}
}

// Compile-time check that bytes import is used via HTTP helper smoke test.
var _ = bytes.NewReader

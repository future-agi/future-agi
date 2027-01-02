package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

func TestRFC8628DeviceAuthEndToEndUnlocksZeroSetupMCPAndSingleUseRace(t *testing.T) {
	t.Setenv("AGENTCC_DEVICE_VERIFICATION_URI", "https://app.example.test/auth/device")
	srv, mr, _, adminToken, _ := newTUIMCPBridgeTestServer(t)

	call := func(method, path, body, bearer string, extra ...[2]string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		req.RemoteAddr = "203.0.113.10:54321"
		if body != "" {
			req.Header.Set("Content-Type", "application/json")
		}
		if bearer != "" {
			req.Header.Set("Authorization", "Bearer "+bearer)
		}
		for _, h := range extra {
			req.Header.Set(h[0], h[1])
		}
		rec := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rec, req)
		return rec
	}

	// 1. Unauthenticated POST /v1/auth/device/start succeeds when explicit HTTPS verification URI is set!
	startRec := call(http.MethodPost, "/v1/auth/device/start", `{}`, "")
	if startRec.Code != http.StatusOK {
		t.Fatalf("device/start status=%d body=%s", startRec.Code, startRec.Body.String())
	}
	var startResp struct {
		DeviceCode              string `json:"deviceCode"`
		DeviceCodeSnake         string `json:"device_code"`
		UserCode                string `json:"userCode"`
		UserCodeSnake           string `json:"user_code"`
		VerificationURI         string `json:"verificationUri"`
		VerificationURIComplete string `json:"verificationUriComplete"`
		ExpiresIn               int    `json:"expiresIn"`
		Interval                int    `json:"interval"`
	}
	if err := json.Unmarshal(startRec.Body.Bytes(), &startResp); err != nil {
		t.Fatal(err)
	}
	if startResp.DeviceCode == "" || startResp.DeviceCode != startResp.DeviceCodeSnake ||
		startResp.UserCode == "" || startResp.UserCode != startResp.UserCodeSnake ||
		startResp.VerificationURI != "https://app.example.test/auth/device" ||
		!strings.Contains(startResp.VerificationURIComplete, "user_code=") ||
		startResp.ExpiresIn <= 0 || startResp.Interval <= 0 {
		t.Fatalf("unexpected device/start response: %+v", startResp)
	}

	// 2. Poll before approval -> 202 authorization_pending; immediate re-poll -> slow_down.
	poll1 := call(http.MethodPost, "/v1/auth/device/poll", `{"deviceCode":"`+startResp.DeviceCode+`"}`, "")
	if poll1.Code != http.StatusAccepted || !strings.Contains(poll1.Body.String(), `"authorization_pending"`) {
		t.Fatalf("poll1=%d %s", poll1.Code, poll1.Body.String())
	}
	poll2 := call(http.MethodPost, "/v1/auth/device/poll", `{"device_code":"`+startResp.DeviceCode+`"}`, "")
	if poll2.Code != http.StatusAccepted || !strings.Contains(poll2.Body.String(), `"slow_down"`) {
		t.Fatalf("poll2 fast re-poll=%d %s", poll2.Code, poll2.Body.String())
	}

	// 3. Approval without admin auth fails 401; caller-supplied access_token fails 400 (P2-5)!
	if unauth := call(http.MethodPost, "/-/auth/device/approve", `{"user_code":"`+startResp.UserCode+`","org_id":"org-a","user_id":"usr-dev1"}`, ""); unauth.Code != http.StatusUnauthorized {
		t.Fatalf("unauthenticated approve MUST fail 401, got %d", unauth.Code)
	}
	if forgedTok := call(http.MethodPost, "/-/auth/device/approve", `{
		"user_code":"`+startResp.UserCode+`","org_id":"org-a","user_id":"usr-dev1","access_token":"forged.jwt.token"
	}`, adminToken); forgedTok.Code != http.StatusBadRequest {
		t.Fatalf("P2-5: caller-supplied access_token MUST fail 400, got %d %s", forgedTok.Code, forgedTok.Body.String())
	}

	// 4. Control plane approves user_code -> stores ONLY approved identity in Redis (NO plaintext JWT at rest, P2-4)!
	approveRec := call(http.MethodPost, "/-/auth/device/approve", `{
		"user_code":"`+startResp.UserCode+`",
		"org_id":"org-a",
		"org_name":"Org A",
		"user_id":"usr-dev1",
		"email":"dev1@example.com",
		"name":"Dev One",
		"bundle_tier":"tier_b",
		"groups":["ws-eng"]
	}`, adminToken)
	if approveRec.Code != http.StatusOK {
		t.Fatalf("approve status=%d body=%s", approveRec.Code, approveRec.Body.String())
	}
	for _, k := range mr.Keys() {
		if val, err := mr.Get(k); err == nil {
			if strings.Contains(val, "access_token") || strings.Contains(val, "eyJ") {
				t.Fatalf("P2-4 violation: Redis key %q contains plaintext access token: %s", k, val)
			}
		}
	}

	// 5. Concurrent single-use consumption race test: 12 concurrent pollers -> EXACTLY ONE gets 200 approved!
	var approvedCount atomic.Int32
	var expiredCount atomic.Int32
	var tokenMu sync.Mutex
	var mintedToken string
	var pollBody []byte
	var wg sync.WaitGroup
	for i := 0; i < 12; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			rec := call(http.MethodPost, "/v1/auth/device/poll", `{"deviceCode":"`+startResp.DeviceCode+`"}`, "")
			switch rec.Code {
			case http.StatusOK:
				approvedCount.Add(1)
				var out struct {
					AccessToken string `json:"accessToken"`
				}
				_ = json.Unmarshal(rec.Body.Bytes(), &out)
				tokenMu.Lock()
				mintedToken = out.AccessToken
				pollBody = append([]byte(nil), rec.Body.Bytes()...)
				tokenMu.Unlock()
			case http.StatusGone:
				expiredCount.Add(1)
			default:
				t.Errorf("unexpected concurrent poll status=%d body=%s", rec.Code, rec.Body.String())
			}
		}()
	}
	wg.Wait()
	if approvedCount.Load() != 1 || expiredCount.Load() != 11 || mintedToken == "" {
		t.Fatalf("single-use race failed: approved=%d expired=%d token_empty=%v", approvedCount.Load(), expiredCount.Load(), mintedToken == "")
	}
	if !strings.Contains(string(pollBody), `"endpoint":"https://gw.example.test/mcp"`) {
		t.Fatalf("approved poll response missing mcp discovery: %s", string(pollBody))
	}

	// 6. Zero-setup proof: mintedToken immediately works on GET /v1/key, POST /mcp, and POST /v1/tools/execute!
	if rec := call(http.MethodGet, "/v1/key", "", mintedToken); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"app_id":"github"`) {
		t.Fatalf("GET /v1/key with device token=%d %s", rec.Code, rec.Body.String())
	}
	if rec := call(http.MethodPost, "/v1/tools/execute", `{"tool":"github__list_issues","arguments":{},"dry_run":false}`, mintedToken); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"text":"ok"`) {
		t.Fatalf("POST /v1/tools/execute with device token=%d %s", rec.Code, rec.Body.String())
	}
	mcpInit := call(http.MethodPost, "/mcp/v/vs_01ENGONLY", crossOrgInit, mintedToken,
		[2]string{"Accept", "application/json, text/event-stream"},
		[2]string{"MCP-Protocol-Version", "2025-06-18"},
	)
	if mcpInit.Code != http.StatusOK {
		t.Fatalf("POST /mcp/v/vs_01ENGONLY with device token=%d %s", mcpInit.Code, mcpInit.Body.String())
	}

	// 7. Authoritative KeyStore seat tier lookup on approve (P2-5): usr-bo is synced in KeyStore as tier_b/bundle_only,
	// so approving with req.bundle_tier="tier_c" & req.billing_mode="bundle_then_wallet" MUST NOT self-escalate!
	sEsc := call(http.MethodPost, "/v1/auth/device/start", `{}`, "")
	var dEsc struct {
		DeviceCode string `json:"deviceCode"`
		UserCode   string `json:"userCode"`
	}
	_ = json.Unmarshal(sEsc.Body.Bytes(), &dEsc)
	if appEsc := call(http.MethodPost, "/-/auth/device/approve", `{
		"user_code":"`+dEsc.UserCode+`","org_id":"org-a","user_id":"usr-bo",
		"bundle_tier":"tier_c","billing_mode":"bundle_then_wallet"
	}`, adminToken); appEsc.Code != http.StatusOK {
		t.Fatalf("approve usr-bo failed: %d %s", appEsc.Code, appEsc.Body.String())
	}
	pollEsc := call(http.MethodPost, "/v1/auth/device/poll", `{"deviceCode":"`+dEsc.DeviceCode+`"}`, "")
	if pollEsc.Code != http.StatusOK {
		t.Fatalf("poll usr-bo failed: %d %s", pollEsc.Code, pollEsc.Body.String())
	}
	var escOut struct {
		AccessToken string `json:"accessToken"`
	}
	_ = json.Unmarshal(pollEsc.Body.Bytes(), &escOut)
	keyEsc := call(http.MethodGet, "/v1/key", "", escOut.AccessToken)
	if keyEsc.Code != http.StatusOK || !strings.Contains(keyEsc.Body.String(), `"tier":"tier_b"`) || !strings.Contains(keyEsc.Body.String(), `"billing_mode":"bundle_only"`) {
		t.Fatalf("P2-5: synced KeyStore seat metadata must override approval tier/billing_mode, got %d %s", keyEsc.Code, keyEsc.Body.String())
	}

	// 8. Deny flow: start -> deny -> poll 403 access_denied -> second poll 410 expired_token.
	s2 := call(http.MethodPost, "/v1/auth/device/start", `{}`, "")
	var d2 struct {
		DeviceCode string `json:"deviceCode"`
		UserCode   string `json:"userCode"`
	}
	_ = json.Unmarshal(s2.Body.Bytes(), &d2)
	if deny := call(http.MethodPost, "/-/auth/device/deny", `{"user_code":"`+d2.UserCode+`"}`, adminToken); deny.Code != http.StatusOK {
		t.Fatalf("deny status=%d %s", deny.Code, deny.Body.String())
	}
	if p := call(http.MethodPost, "/v1/auth/device/poll", `{"deviceCode":"`+d2.DeviceCode+`"}`, ""); p.Code != http.StatusForbidden || !strings.Contains(p.Body.String(), `"access_denied"`) {
		t.Fatalf("denied poll status=%d %s", p.Code, p.Body.String())
	}
	if p := call(http.MethodPost, "/v1/auth/device/poll", `{"deviceCode":"`+d2.DeviceCode+`"}`, ""); p.Code != http.StatusGone {
		t.Fatalf("re-poll after deny MUST be 410, got %d", p.Code)
	}
}

// P1-4 regression: POST /v1/auth/device/start MUST fail closed with 404 unless an
// explicit HTTPS verification URL (or loopback HTTP for tests) + TUI secret + bundle auth are configured.
// It MUST NEVER derive verification_uri from cfg.MCP.Django.BaseURL!
func TestDeviceAuthDisabledFailClosed404WithoutExplicitHTTPSURI(t *testing.T) {
	srv, _, _, _, _ := newTUIMCPBridgeTestServer(t)
	srv.cfg.MCP.Django.BaseURL = "http://backend.internal:8000"

	postStart := func() *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/auth/device/start", strings.NewReader(`{}`))
		req.Header.Set("Content-Type", "application/json")
		req.RemoteAddr = "198.51.100.1:12345"
		rec := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rec, req)
		return rec
	}

	// 1. Unset env var (even though Django.BaseURL IS set!) -> 404 device_auth_disabled!
	t.Setenv("AGENTCC_DEVICE_VERIFICATION_URI", "")
	rec := postStart()
	if rec.Code != http.StatusNotFound || !strings.Contains(rec.Body.String(), "device_auth_disabled") || strings.Contains(rec.Body.String(), "Unknown endpoint") {
		t.Fatalf("P1-4: unconfigured device/start must return 404 device_auth_disabled, got %d %s", rec.Code, rec.Body.String())
	}

	// 2. Non-HTTPS non-loopback URI -> 404!
	t.Setenv("AGENTCC_DEVICE_VERIFICATION_URI", "http://app.example.test/auth/device")
	if rec := postStart(); rec.Code != http.StatusNotFound {
		t.Fatalf("P1-4: plain HTTP non-loopback verification URI must return 404, got %d %s", rec.Code, rec.Body.String())
	}

	// 3. Loopback HTTP URI (for tests/local dev) -> 200 OK!
	t.Setenv("AGENTCC_DEVICE_VERIFICATION_URI", "http://127.0.0.1:3000/auth/device")
	if rec := postStart(); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"verificationUri":"http://127.0.0.1:3000/auth/device"`) {
		t.Fatalf("P1-4: loopback HTTP verification URI must be allowed for tests, got %d %s", rec.Code, rec.Body.String())
	}

	// 4. Missing TUI JWT secret -> 404!
	t.Setenv("AGENTCC_DEVICE_VERIFICATION_URI", "https://app.example.test/auth/device")
	t.Setenv("AGENTCC_TUI_JWT_SECRET", "")
	srv.cfg.Routing.OSSBundle.TUIJWTSecret = ""
	if rec := postStart(); rec.Code != http.StatusNotFound {
		t.Fatalf("P1-4: missing TUI JWT secret must return 404, got %d %s", rec.Code, rec.Body.String())
	}
}

// P1-3 + P2-1 + P2-6 regression:
// - IPv6 /64 prefix bucketing prevents host-rotation rate-limit bypass
// - rateByIP map is hard-bounded to deviceAuthMaxRateIPs
// - Redis global pending cap (deviceAuthMaxPending) is enforced atomically & prunes expired entries
// - Concurrent pending polls and approval in Redis NEVER clobber "approved" (Lua CAS)
func TestDeviceAuthIPv6RateBucketMapCapRedisPendingCapAndConcurrentPollApprove(t *testing.T) {
	// 1. IPv6 /64 bucketing + bounded map cap.
	st := newDeviceAuthStore(nil, "test:")
	now := time.Date(2027, 1, 2, 12, 0, 0, 0, time.UTC)
	st.now = func() time.Time { return now }

	if got := deviceRateLimitBucketIP("2001:db8:abcd:0001::42"); got != "2001:db8:abcd:1::/64" {
		t.Fatalf("unexpected IPv6 /64 bucket: %q", got)
	}
	for i := 1; i <= deviceAuthStartRateMax; i++ {
		ip := fmt.Sprintf("[2001:db8:abcd:0001::%x]:44321", i)
		if !st.allowStartIP(ip) {
			t.Fatalf("request %d inside /64 should be allowed", i)
		}
	}
	// 31st request from a brand-new host in the SAME /64 MUST be rate-limited!
	if st.allowStartIP("2001:db8:abcd:0001::ffff") {
		t.Fatalf("P1-3: IPv6 /64 rotation bypassed start rate limit")
	}
	// A different /64 is unaffected!
	if !st.allowStartIP("2001:db8:abcd:0002::1") {
		t.Fatalf("different IPv6 /64 should be allowed")
	}

	// Hard cap on rateByIP map size.
	stCap := newDeviceAuthStore(nil, "cap:")
	stCap.now = func() time.Time { return now }
	stCap.mu.Lock()
	for i := 0; i < deviceAuthMaxRateIPs; i++ {
		stCap.rateByIP[fmt.Sprintf("start:10.%d.%d.%d", (i>>16)&0xff, (i>>8)&0xff, i&0xff)] = []time.Time{now}
	}
	stCap.lastRateSweep = now
	stCap.mu.Unlock()
	if stCap.allowStartIP("203.0.113.99") {
		t.Fatalf("P1-3: saturated rateByIP map must fail closed for new IP")
	}
	if len(stCap.rateByIP) > deviceAuthMaxRateIPs {
		t.Fatalf("P1-3: rateByIP grew past cap: %d > %d", len(stCap.rateByIP), deviceAuthMaxRateIPs)
	}

	// 2. Redis global pending cap (atomic ZSET in miniredis) + self-pruning on expiry!
	mr := miniredis.RunT(t)
	rc, err := redisstate.NewClient(redisstate.Config{Address: mr.Addr(), Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = rc.Close() })

	rst := newDeviceAuthStore(rc, "rad:")
	curNow := now
	rst.now = func() time.Time { return curNow }

	// Seed exactly deviceAuthMaxPending active hashes in the Redis pending ZSET.
	members := make([]redis.Z, deviceAuthMaxPending)
	expUnix := float64(curNow.Add(5 * time.Minute).Unix())
	for i := 0; i < deviceAuthMaxPending; i++ {
		members[i] = redis.Z{Score: expUnix, Member: fmt.Sprintf("hash-%d", i)}
	}
	if err := rc.Redis().ZAdd(context.Background(), rst.prefix+"pending", members...).Err(); err != nil {
		t.Fatal(err)
	}
	recOver := &deviceAuthRecord{
		DeviceHash:  hashDeviceCode("fidc_overcap"),
		UserCode:    "ABCD-EFGH",
		Status:      "pending",
		CreatedAt:   curNow,
		ExpiresAt:   curNow.Add(deviceAuthDefaultTTL),
		IntervalSec: deviceAuthPollIntervalSec,
	}
	if err := rst.put(context.Background(), recOver); err == nil || !strings.Contains(err.Error(), "too many pending") {
		t.Fatalf("P1-3: Redis global pending cap must reject 10001st session, got err=%v", err)
	}
	// Advance clock past the seeded entries' expiry -> ZREMRANGEBYSCORE prunes them and put succeeds!
	curNow = curNow.Add(6 * time.Minute)
	recOver.CreatedAt = curNow
	recOver.ExpiresAt = curNow.Add(deviceAuthDefaultTTL)
	if err := rst.put(context.Background(), recOver); err != nil {
		t.Fatalf("P1-3: expired pending entries should be pruned automatically in Redis, got err=%v", err)
	}

	// 3. P2-1 atomic Lua CAS race test: concurrent polls while approve runs in Redis MUST NEVER lose "approved"!
	for iter := 0; iter < 10; iter++ {
		devCode, userCode, _, err := generateDeviceAndUserCodes()
		if err != nil {
			t.Fatal(err)
		}
		r0 := &deviceAuthRecord{
			DeviceHash:  hashDeviceCode(devCode),
			UserCode:    userCode,
			Status:      "pending",
			CreatedAt:   curNow,
			ExpiresAt:   curNow.Add(deviceAuthDefaultTTL),
			IntervalSec: deviceAuthPollIntervalSec,
		}
		if err := rst.put(context.Background(), r0); err != nil {
			t.Fatal(err)
		}

		var gotApproved atomic.Int32
		var startWG sync.WaitGroup
		startWG.Add(1)
		var wg sync.WaitGroup

		// 6 concurrent pollers hammering poll while approve fires concurrently.
		for p := 0; p < 6; p++ {
			wg.Add(1)
			go func() {
				defer wg.Done()
				startWG.Wait()
				for attempt := 0; attempt < 20; attempt++ {
					got, _, found, pErr := rst.poll(context.Background(), devCode)
					if pErr != nil {
						continue
					}
					if !found {
						return
					}
					if got.Status == "approved" {
						gotApproved.Add(1)
						return
					}
				}
			}()
		}

		wg.Add(1)
		go func() {
			defer wg.Done()
			startWG.Wait()
			_, ok, aErr := rst.updateByUserCode(context.Background(), userCode, func(rec *deviceAuthRecord) error {
				rec.Status = "approved"
				rec.FamilyID = "fam-cas-test"
				rec.TokenExpAt = curNow.Add(time.Hour)
				return nil
			})
			if aErr != nil || !ok {
				t.Errorf("iter %d: approve failed under concurrent poll: ok=%v err=%v", iter, ok, aErr)
			}
		}()

		startWG.Done()
		wg.Wait()

		// If none of the concurrent polls caught it before finishing their loop, one final poll MUST see approved!
		if gotApproved.Load() == 0 {
			got, _, found, pErr := rst.poll(context.Background(), devCode)
			if pErr != nil || !found || got == nil || got.Status != "approved" {
				t.Fatalf("P2-1 iter %d: approval was lost/overwritten by concurrent pending poll! found=%v got=%+v err=%v", iter, found, got, pErr)
			}
			gotApproved.Add(1)
		}
		if gotApproved.Load() != 1 {
			t.Fatalf("P2-1 iter %d: approved record consumed %d times, want 1", iter, gotApproved.Load())
		}
	}
}

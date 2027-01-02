package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
)

func TestRFC8628DeviceAuthEndToEndUnlocksZeroSetupMCPAndSingleUseRace(t *testing.T) {
	srv, _, _, adminToken, _ := newTUIMCPBridgeTestServer(t)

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

	// 1. Unauthenticated POST /v1/auth/device/start succeeds even with Auth.Enabled=true!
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
		!strings.HasPrefix(startResp.VerificationURI, "https://app.example.test/auth/device") ||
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

	// 3. Approval without admin auth fails 401.
	if unauth := call(http.MethodPost, "/-/auth/device/approve", `{"user_code":"`+startResp.UserCode+`","org_id":"org-a","user_id":"usr-dev1"}`, ""); unauth.Code != http.StatusUnauthorized {
		t.Fatalf("unauthenticated approve MUST fail 401, got %d", unauth.Code)
	}

	// 4. Control plane approves user_code -> gateway mints HS256 TUI session JWT.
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
	if rec := call(http.MethodPost, "/v1/tools/execute", `{"tool":"github__list_issues","arguments":{}}`, mintedToken); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"text":"ok"`) {
		t.Fatalf("POST /v1/tools/execute with device token=%d %s", rec.Code, rec.Body.String())
	}
	mcpInit := call(http.MethodPost, "/mcp/v/vs_01ENGONLY", crossOrgInit, mintedToken,
		[2]string{"Accept", "application/json, text/event-stream"},
		[2]string{"MCP-Protocol-Version", "2025-06-18"},
	)
	if mcpInit.Code != http.StatusOK {
		t.Fatalf("POST /mcp/v/vs_01ENGONLY with device token=%d %s", mcpInit.Code, mcpInit.Body.String())
	}

	// 7. Deny flow: start -> deny -> poll 403 access_denied -> second poll 410 expired_token.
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

package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/async"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func providerLockBuildErrorGateway(t *testing.T, witness *lockedFallbackWitness, orgProviders map[string]*tenant.ProviderConfig, includeOrgBase bool) (*Server, *httptest.Server) {
	t.Helper()
	a := lockedFallbackUpstream(t, "operator-a", witness)
	b := lockedFallbackUpstream(t, "operator-b", witness)
	orgA := lockedFallbackUpstream(t, "org-a", witness)
	cfg := lockedFallbackConfig(a.URL, b.URL, false)

	var orgBases map[string]config.ProviderConfig
	if includeOrgBase {
		orgBases = map[string]config.ProviderConfig{
			"a": {BaseURL: orgA.URL, APIFormat: "openai", Models: []string{"primary-model", "backup-model"}},
		}
	} else {
		orgBases = map[string]config.ProviderConfig{}
	}
	return lockedFallbackServer(t, cfg, &tenant.OrgConfig{Providers: orgProviders}, orgBases)
}

func postLockedChatHTTP(t *testing.T, gatewayURL, apiKey, model string, stream bool, lockTarget string) (int, []byte) {
	t.Helper()
	payload := fmt.Sprintf(`{"model":%q,"stream":%t,"messages":[{"role":"user","content":"probe"}]}`, model, stream)
	req, err := http.NewRequest(http.MethodPost, gatewayURL+"/v1/chat/completions", strings.NewReader(payload))
	if err != nil {
		t.Fatalf("new chat request: %v", err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+apiKey)
	if lockTarget != "" {
		req.Header.Set("X-Agentcc-Provider-Lock", lockTarget)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("POST /v1/chat/completions: %v", err)
	}
	body, readErr := io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if readErr != nil {
		t.Fatalf("read chat response: %v", readErr)
	}
	return resp.StatusCode, body
}

func pollLockedAsyncJobHTTP(t *testing.T, gatewayURL, apiKey, jobID string) async.JobResponse {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for {
		req, err := http.NewRequest(http.MethodGet, gatewayURL+"/v1/async/"+jobID, nil)
		if err != nil {
			t.Fatalf("new async poll request: %v", err)
		}
		req.Header.Set("Authorization", "Bearer "+apiKey)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("GET /v1/async/%s: %v", jobID, err)
		}
		raw, readErr := io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		if readErr != nil {
			t.Fatalf("read async poll response: %v", readErr)
		}
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("GET /v1/async/%s status=%d body=%s", jobID, resp.StatusCode, raw)
		}
		var jobResp async.JobResponse
		if err := json.Unmarshal(raw, &jobResp); err != nil {
			t.Fatalf("decode async poll response %s: %v", raw, err)
		}
		if jobResp.Status == async.StatusFailed || jobResp.Status == async.StatusCompleted {
			return jobResp
		}
		if time.Now().After(deadline) {
			t.Fatalf("async job %s still %q after 5s", jobID, jobResp.Status)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// TestProviderLockOrgBuildErrorSyncHTTP verifies that when an org has enabled
// credentials for a locked provider whose instance fails to build, both byok
// and managed keys receive orgProviderError instead of a misleading 403
// provider_lock_not_allowed or silent fallback to the operator provider.
func TestProviderLockOrgBuildErrorSyncHTTP(t *testing.T) {
	failureModes := []struct {
		name           string
		orgProviders   map[string]*tenant.ProviderConfig
		includeOrgBase bool
		wantStatus     int
		wantCode       string
	}{
		{
			name: "blocked_loopback_base_url",
			orgProviders: map[string]*tenant.ProviderConfig{
				"a": {
					Enabled: true,
					APIKey:  "synthetic-org-a",
					BaseURL: "http://127.0.0.1:9/v1",
					Models:  []string{"primary-model", "backup-model"},
				},
			},
			includeOrgBase: true,
			wantStatus:     http.StatusForbidden,
			wantCode:       "provider_base_url_blocked",
		},
		{
			name: "invalid_base_url",
			orgProviders: map[string]*tenant.ProviderConfig{
				"a": {
					Enabled: true,
					APIKey:  "synthetic-org-a",
					BaseURL: "://bad-url",
					Models:  []string{"primary-model", "backup-model"},
				},
			},
			includeOrgBase: true,
			wantStatus:     http.StatusBadGateway,
			wantCode:       "provider_base_url_unusable",
		},
		{
			name: "unsupported_api_format",
			orgProviders: map[string]*tenant.ProviderConfig{
				"a": {
					Enabled:   true,
					APIKey:    "synthetic-org-a",
					BaseURL:   "http://203.0.113.7:8080/v1",
					APIFormat: "unsupported-format",
					Models:    []string{"primary-model", "backup-model"},
				},
			},
			includeOrgBase: false,
			wantStatus:     http.StatusBadGateway,
			wantCode:       "provider_unavailable",
		},
	}

	keys := []struct {
		name string
		key  string
	}{
		{name: "byok", key: "synthetic-org-probe"},
		{name: "managed", key: lockedFallbackManagedKey},
	}

	for _, fm := range failureModes {
		for _, k := range keys {
			for _, stream := range []bool{false, true} {
				t.Run(fmt.Sprintf("%s/%s/stream=%t", fm.name, k.name, stream), func(t *testing.T) {
					var witness lockedFallbackWitness
					_, gateway := providerLockBuildErrorGateway(t, &witness, fm.orgProviders, fm.includeOrgBase)

					status, body := postLockedChatHTTP(t, gateway.URL, k.key, "backup-model", stream, "a")
					if status != fm.wantStatus {
						t.Fatalf("status = %d, want %d (body=%s)", status, fm.wantStatus, body)
					}

					var errResp models.ErrorResponse
					if err := json.Unmarshal(body, &errResp); err != nil {
						t.Fatalf("decode error envelope %s: %v", body, err)
					}
					if errResp.Error.Code != fm.wantCode {
						t.Fatalf("error code = %q, want %q (message=%q)", errResp.Error.Code, fm.wantCode, errResp.Error.Message)
					}
					if strings.Contains(errResp.Error.Code, "provider_lock_not_allowed") {
						t.Fatalf("unexpected misleading provider_lock_not_allowed: %s", body)
					}
					if !strings.Contains(errResp.Error.Message, `model "backup-model"`) || !strings.Contains(errResp.Error.Message, `provider "a"`) {
						t.Errorf("error message = %q, want model and provider context", errResp.Error.Message)
					}
					if calls := witness.snapshot(); len(calls) != 0 {
						t.Fatalf("unexpected upstream calls: %q", calls)
					}
				})
			}
		}
	}
}

// TestProviderLockOrgBuildErrorAsyncWorkerHTTP exercises the async worker
// queuedOrgProvider path and real HTTP GET /v1/async/{job_id} polling when an
// org's locked provider fails to build at execution time.
func TestProviderLockOrgBuildErrorAsyncWorkerHTTP(t *testing.T) {
	failureModes := []struct {
		name           string
		orgProviders   map[string]*tenant.ProviderConfig
		includeOrgBase bool
		wantStatus     int
		wantCode       string
	}{
		{
			name: "blocked_loopback_base_url",
			orgProviders: map[string]*tenant.ProviderConfig{
				"a": {
					Enabled: true,
					APIKey:  "synthetic-org-a",
					BaseURL: "http://127.0.0.1:9/v1",
					Models:  []string{"primary-model", "backup-model"},
				},
			},
			includeOrgBase: true,
			wantStatus:     http.StatusForbidden,
			wantCode:       "provider_base_url_blocked",
		},
		{
			name: "invalid_base_url",
			orgProviders: map[string]*tenant.ProviderConfig{
				"a": {
					Enabled: true,
					APIKey:  "synthetic-org-a",
					BaseURL: "://bad-url",
					Models:  []string{"primary-model", "backup-model"},
				},
			},
			includeOrgBase: true,
			wantStatus:     http.StatusBadGateway,
			wantCode:       "provider_base_url_unusable",
		},
		{
			name: "unsupported_api_format",
			orgProviders: map[string]*tenant.ProviderConfig{
				"a": {
					Enabled:   true,
					APIKey:    "synthetic-org-a",
					BaseURL:   "http://203.0.113.7:8080/v1",
					APIFormat: "unsupported-format",
					Models:    []string{"primary-model", "backup-model"},
				},
			},
			includeOrgBase: false,
			wantStatus:     http.StatusBadGateway,
			wantCode:       "provider_unavailable",
		},
	}

	keys := []struct {
		name    string
		keyType string
		key     string
	}{
		{name: "byok", keyType: "byok", key: "synthetic-org-probe"},
		{name: "managed", keyType: "managed", key: lockedFallbackManagedKey},
	}

	for _, fm := range failureModes {
		for _, k := range keys {
			t.Run(fmt.Sprintf("%s/%s", fm.name, k.name), func(t *testing.T) {
				var witness lockedFallbackWitness
				srv, gateway := providerLockBuildErrorGateway(t, &witness, fm.orgProviders, fm.includeOrgBase)

				now := time.Now()
				contentJSON, _ := json.Marshal("queued probe")
				job := &async.Job{
					ID:           async.GenerateJobID(),
					Status:       async.StatusQueued,
					OrgID:        "synthetic-org",
					Principal:    "org:synthetic-org",
					EndpointType: "chat",
					Request: &models.ChatCompletionRequest{
						Model:    "backup-model",
						Messages: []models.Message{{Role: "user", Content: contentJSON}},
					},
					Metadata: map[string]string{
						"authorization":        "Bearer " + k.key,
						"key_type":             k.keyType,
						"key_org_id":           "synthetic-org",
						"org_id":               "synthetic-org",
						"provider_locked":      "true",
						"provider_lock_target": "a",
					},
					Exec: func(ctx context.Context) (*async.Execution, error) {
						rc := &models.RequestContext{
							Model: "backup-model",
							Metadata: map[string]string{
								"authorization":        "Bearer " + k.key,
								"key_type":             k.keyType,
								"key_org_id":           "synthetic-org",
								"org_id":               "synthetic-org",
								"provider_locked":      "true",
								"provider_lock_target": "a",
							},
						}
						_, _, err := srv.handlers.queuedOrgProvider(ctx, rc, "backup-model")
						return nil, err
					},
					CreatedAt: now,
					TTL:       time.Minute,
					ExpiresAt: now.Add(time.Hour),
				}
				srv.handlers.asyncWorker.Submit(job)

				jobResp := pollLockedAsyncJobHTTP(t, gateway.URL, k.key, job.ID)
				if jobResp.Status != async.StatusFailed || jobResp.Error == nil {
					t.Fatalf("async job = %+v, want failed with APIError", jobResp)
				}
				if jobResp.Error.Status != fm.wantStatus || jobResp.Error.Code != fm.wantCode {
					t.Fatalf("async job error = %+v, want status=%d code=%q", jobResp.Error, fm.wantStatus, fm.wantCode)
				}
				if !strings.Contains(jobResp.Error.Message, `model "backup-model"`) || !strings.Contains(jobResp.Error.Message, `provider "a"`) {
					t.Errorf("async job error message = %q, want model and provider context", jobResp.Error.Message)
				}
				if calls := witness.snapshot(); len(calls) != 0 {
					t.Fatalf("unexpected upstream calls: %q", calls)
				}
			})
		}
	}
}

// TestQueuedOrgProviderPopulatesModelOnBuildError ensures queuedOrgProvider
// populates rc.Model from its model argument before calling resolveLockedProvider,
// so orgProviderError includes the model name even when rc.Model starts empty.
func TestQueuedOrgProviderPopulatesModelOnBuildError(t *testing.T) {
	var witness lockedFallbackWitness
	srv, _ := providerLockBuildErrorGateway(t, &witness, map[string]*tenant.ProviderConfig{
		"a": {
			Enabled:   true,
			APIKey:    "synthetic-org-a",
			BaseURL:   "http://203.0.113.7:8080/v1",
			APIFormat: "unsupported-format",
			Models:    []string{"backup-model"},
		},
	}, false)

	rc := &models.RequestContext{
		Metadata: map[string]string{
			"key_type":             "byok",
			"key_org_id":           "synthetic-org",
			"org_id":               "synthetic-org",
			"provider_locked":      "true",
			"provider_lock_target": "a",
		},
	}

	p, resolvedModel, err := srv.handlers.queuedOrgProvider(context.Background(), rc, "backup-model")
	if p != nil || resolvedModel != "" {
		t.Fatalf("queuedOrgProvider returned provider=%v model=%q, want nil/empty on build error", p, resolvedModel)
	}
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		t.Fatalf("queuedOrgProvider err = %v, want *models.APIError", err)
	}
	if apiErr.Status != http.StatusBadGateway || apiErr.Code != "provider_unavailable" {
		t.Fatalf("apiErr = %+v, want 502 provider_unavailable", apiErr)
	}
	if !strings.Contains(apiErr.Message, `model "backup-model"`) || !strings.Contains(apiErr.Message, `provider "a"`) {
		t.Errorf("apiErr.Message = %q, want model \"backup-model\" and provider \"a\"", apiErr.Message)
	}
	// Also verify providers.BaseURLError path preserves 403 provider_base_url_blocked.
	srv.handlers.tenantStore.Set("synthetic-org", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"a": {
				Enabled: true,
				APIKey:  "synthetic-org-a",
				BaseURL: "http://127.0.0.1:9/v1",
				Models:  []string{"backup-model"},
			},
		},
	})
	cache2 := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"a": {BaseURL: "https://api.example.test", APIFormat: "openai", Models: []string{"backup-model"}},
	}, false)
	t.Cleanup(cache2.EvictAll)
	srv.handlers.orgProviderCache = cache2
	rc2 := &models.RequestContext{
		Metadata: map[string]string{
			"key_type":             "byok",
			"key_org_id":           "synthetic-org",
			"org_id":               "synthetic-org",
			"provider_locked":      "true",
			"provider_lock_target": "a",
		},
	}
	_, _, err2 := srv.handlers.queuedOrgProvider(context.Background(), rc2, "backup-model")
	var apiErr2 *models.APIError
	if !errors.As(err2, &apiErr2) || apiErr2.Status != http.StatusForbidden || apiErr2.Code != "provider_base_url_blocked" {
		t.Fatalf("blocked BaseURL err = %v, want 403 provider_base_url_blocked", err2)
	}
}

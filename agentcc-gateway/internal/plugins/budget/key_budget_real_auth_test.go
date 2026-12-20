package budget

import (
	"context"
	"testing"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// TestKeyBudgetEnforcedViaRealAuthPluginByIDAndName runs the real auth plugin
// before the budget plugin, with no injected auth metadata. The auth plugin
// sets auth_key_id (the gateway key id) and auth_key_name, so a hard key budget
// keyed by either form must refuse calls once spent. These are the only two key
// forms Django accepts at save time (budget_validation.match_budget_keys).
func TestKeyBudgetEnforcedViaRealAuthPluginByIDAndName(t *testing.T) {
	for _, mode := range []string{"by_gateway_key_id", "by_key_name"} {
		t.Run(mode, func(t *testing.T) {
			keyStore := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
			apiKey, rawKey := keyStore.Create(
				"prod-key-"+mode,
				"owner",
				nil,
				nil,
				map[string]string{"org_id": "org-auth-budget"},
				"off",
			)
			if apiKey == nil || rawKey == "" {
				t.Fatal("Create key failed")
			}
			authPlg := authplugin.New(keyStore, true)

			budgetKey := apiKey.ID
			if mode == "by_key_name" {
				budgetKey = apiKey.Name
			}
			store := testTenantStore("org-auth-budget", &tenant.BudgetsConfig{
				Enabled:       true,
				DefaultPeriod: "daily",
				Keys: map[string]*tenant.BudgetLevelConfig{
					budgetKey: {
						Limit:  0.00004,
						Period: "daily",
						Action: tenant.BudgetActionBlock,
					},
				},
			})
			budgetPlg := New(nil, testPricing(), false, store)

			admitted := 0
			refused := 0
			for i := 0; i < 10; i++ {
				rc := &models.RequestContext{
					RequestID: "req-auth-budget",
					Model:     "openai/gpt-4o-mini",
					Provider:  "openrouter",
					Metadata:  map[string]string{"authorization": "Bearer " + rawKey},
				}
				authRes := authPlg.ProcessRequest(context.Background(), rc)
				if authRes.Error != nil {
					t.Fatalf("auth failed on call %d: %v", i, authRes.Error)
				}
				// Verify auth plugin populated auth_key_id and auth_key_name without test injection.
				if rc.Metadata["auth_key_id"] != apiKey.ID || rc.Metadata["auth_key_name"] != apiKey.Name {
					t.Fatalf("auth metadata mismatch: id=%q name=%q", rc.Metadata["auth_key_id"], rc.Metadata["auth_key_name"])
				}
				bRes := budgetPlg.ProcessRequest(context.Background(), rc)
				if bRes.Error != nil {
					if bRes.Error.Status != 429 {
						t.Fatalf("call %d: status = %d, want 429", i, bRes.Error.Status)
					}
					refused++
					continue
				}
				admitted++
				rc.Metadata["cost"] = "0.00001"
				rc.Response = &models.ChatCompletionResponse{}
				budgetPlg.ProcessResponse(context.Background(), rc)
			}
			if admitted != 4 || refused != 6 {
				t.Fatalf("%s: admitted=%d refused=%d, want 4 and 6", mode, admitted, refused)
			}
		})
	}
}

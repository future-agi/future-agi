package server

import (
	"encoding/json"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// keyHealthHandler reports refusal counts without credential values or hashes.
func (s *Server) keyHealthHandler(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	total, reasons := s.keyStore.ConfigKeysRefused()
	hold := s.budgetHoldSummary()
	w.Header().Set("Content-Type", "application/json")
	body := map[string]interface{}{
		"status": "ok", "config_keys_refused": total,
		"config_keys_refused_by_reason": reasons,
		"key_list_loaded":               s.keyStore.KeyListLoaded(),
		"platform_key_billing":          models.HonouredKeyBilling(),
		// The start-up spend seed's hold on the blocking budgets (OME-1159).
		"budgets_held": hold != "",
		"budgets":      hold,
	}
	if report := s.stateStoreDurability.Load(); report != nil {
		body["state_store"] = report
	}
	if s.accountPoolInitErr != nil {
		body["account_pool_error"] = s.accountPoolInitErr.Error()
	}
	json.NewEncoder(w).Encode(body)
}

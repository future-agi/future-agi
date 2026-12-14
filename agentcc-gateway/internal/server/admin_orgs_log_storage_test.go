package server

import (
	"encoding/json"
	"strings"
	"testing"

	gatewayadmin "github.com/futureagi/agentcc-gateway/internal/contracts/generated"
)

// The org config endpoints decode with DisallowUnknownFields, so the gateway
// must accept privacy.gateway_log_storage_mode before Django sends it
// (OME-2661), and the mode must reach the tenant config.
func TestOrgConfigContractCarriesGatewayLogStorageMode(t *testing.T) {
	body := `{"privacy":{"enabled":false,"gateway_log_storage_mode":"off"}}`
	var contractCfg gatewayadmin.OrgConfig
	decoder := json.NewDecoder(strings.NewReader(body))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&contractCfg); err != nil {
		t.Fatalf("strict decode refused the storage mode: %v", err)
	}
	cfg, err := gatewayContractOrgConfigToTenant(&contractCfg)
	if err != nil {
		t.Fatalf("convert: %v", err)
	}
	if cfg.Privacy == nil || cfg.Privacy.GatewayLogStorageMode != "off" || !cfg.Privacy.LogContentWithheld() {
		t.Fatalf("tenant privacy = %+v, want gateway_log_storage_mode off and content withheld", cfg.Privacy)
	}
}

package providers

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// An organization's own entry says for itself whether all fields go out, and leaves the
// node's word when it says nothing.
func TestAnOrganizationsEntrySaysWhetherAllFieldsGoOut(t *testing.T) {
	yes, no := true, false
	for _, tc := range []struct {
		node bool
		own  *bool
		want bool
	}{{false, nil, false}, {true, nil, true}, {false, &yes, true}, {true, &no, false}} {
		got := resolveOrgConfig(config.ProviderConfig{PassUnknownOptions: tc.node}, "k", &tenant.ProviderConfig{PassUnknownOptions: tc.own})
		if got.PassUnknownOptions != tc.want {
			t.Errorf("node %t: %t, want %t", tc.node, got.PassUnknownOptions, tc.want)
		}
	}
}

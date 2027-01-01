package openai

import (
	"fmt"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestParseProviderErrorWithholdsNonJSONBodiesQuotingKeys(t *testing.T) {
	const (
		fixedMsg   = "The provider returned an error whose details are not shown."
		orgKey     = "org-key-fixture-9f8e7d6c5b4a/seg"
		orgKeyEsc  = `org-key-fixture-9f8e7d6c5b4a\/seg`
		regKey     = "reg-key-fixture-1a2b3c4d5e6f/seg"
		regKeyEsc  = `reg-key-fixture-1a2b3c4d5e6f\/seg`
	)
	models.AddConfigSecrets(regKey)

	cases := []struct {
		name   string
		status int
		body   string
	}{
		{"raw provider key", http.StatusBadRequest, "upstream refused key " + orgKey + " on route"},
		{"escaped provider key", http.StatusBadRequest, "upstream refused key " + orgKeyEsc + " on route"},
		{"shortened boundary provider key", http.StatusUnprocessableEntity, strings.Repeat("a", 492) + " " + orgKey + " tail"},
		{"raw registered key", http.StatusBadRequest, "upstream refused key " + regKey + " on route"},
		{"escaped registered key", http.StatusBadRequest, "upstream refused key " + regKeyEsc + " on route"},
		{"shortened boundary registered key", http.StatusBadRequest, strings.Repeat("b", 492) + " " + regKey + " tail"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			err := parseProviderError(tc.status, []byte(tc.body), orgKey)
			if err.Status != http.StatusBadGateway {
				t.Errorf("Status = %d, want %d", err.Status, http.StatusBadGateway)
			}
			if err.UpstreamStatus != tc.status || err.ProviderStatus != tc.status {
				t.Errorf("UpstreamStatus/ProviderStatus = %d/%d, want %d", err.UpstreamStatus, err.ProviderStatus, tc.status)
			}
			if wantCode := fmt.Sprintf("provider_%d", tc.status); err.Code != wantCode {
				t.Errorf("Code = %q, want %q", err.Code, wantCode)
			}
			if err.Type != models.ErrTypeUpstream {
				t.Errorf("Type = %q, want %q", err.Type, models.ErrTypeUpstream)
			}
			if err.Message != fixedMsg {
				t.Errorf("Message = %q, want %q", err.Message, fixedMsg)
			}
			if !err.SynthesizedType || !err.SynthesizedCode {
				t.Errorf("expected synthesized type/code flags on withheld error: %+v", err)
			}
		})
	}

	t.Run("plain non-JSON body without key passes through", func(t *testing.T) {
		err := parseProviderError(http.StatusBadRequest, []byte("plain upstream refusal"), orgKey)
		if err.Status != http.StatusBadGateway {
			t.Errorf("Status = %d, want %d", err.Status, http.StatusBadGateway)
		}
		if !strings.Contains(err.Message, "plain upstream refusal") {
			t.Errorf("Message = %q, want original plain text preserved", err.Message)
		}
	})
}

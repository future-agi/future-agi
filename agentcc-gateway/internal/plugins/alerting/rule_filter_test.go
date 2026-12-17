package alerting

import (
	"context"
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// TH-15429: an org rule with filters counts only the requests of its keys,
// metadata and status classes, so each team's rule reaches its own channel.
// The org config is read from the JSON the platform pushes.
func routedOrgAlerting(t *testing.T, checkoutURL, billingURL string) *tenant.OrgConfig {
	t.Helper()
	doc := `{"alerting":{"enabled":true,
		"rules":[
			{"name":"checkout-5xx","metric":"error_count","condition":">=","threshold":1,"cooldown":"0s",
			 "channels":["checkout"],
			 "filters":{"metadata":{"application":["checkout"]},"status_classes":["5xx"]}},
			{"name":"billing-key","metric":"request_count","condition":">=","threshold":1,"cooldown":"0s",
			 "channels":["billing"],
			 "filters":{"api_keys":["billing-prod"]}}
		],
		"channels":[
			{"name":"checkout","type":"webhook","url":"` + checkoutURL + `"},
			{"name":"billing","type":"webhook","url":"` + billingURL + `"}
		]}}`
	var cfg tenant.OrgConfig
	if err := json.Unmarshal([]byte(doc), &cfg); err != nil {
		t.Fatalf("org config JSON: %v", err)
	}
	return &cfg
}

func routedRequest(orgID, keyName, application string, err error) *models.RequestContext {
	rc := newTestRC()
	rc.Metadata[tenant.MetadataKeyOrgID] = orgID
	rc.Metadata["auth_key_name"] = keyName
	rc.Metadata["auth_key_id"] = "id-" + keyName
	if application != "" {
		rc.Metadata["application"] = application
	}
	if err != nil {
		rc.Response = nil
		rc.Errors = append(rc.Errors, err)
	}
	return rc
}

func TestOrgRuleFiltersRouteAlertsToTheirChannel(t *testing.T) {
	checkout, billing := newBodyRecorder(t), newBodyRecorder(t)
	store := tenant.NewStore()
	store.Set("org-a", routedOrgAlerting(t, checkout.srv.URL+"/hook", billing.srv.URL+"/hook"))
	p := New(nil, false, store, egressGuard(t, checkout.hostPort(), billing.hostPort()))

	// A checkout 4xx: not the 5xx class the checkout rule counts, and not
	// the billing key.
	p.ProcessResponse(context.Background(), routedRequest("org-a", "checkout-prod", "checkout",
		&models.APIError{Status: 403, Code: "model_not_allowed", Message: "refused"}))
	if n, m := len(checkout.Bodies()), len(billing.Bodies()); n != 0 || m != 0 {
		t.Fatalf("a checkout 403 sent %d checkout and %d billing alerts, want 0 and 0", n, m)
	}

	// A provider's own 500 is the provider class, not 5xx.
	p.ProcessResponse(context.Background(), routedRequest("org-a", "checkout-prod", "checkout",
		&models.APIError{Status: 500, ProviderStatus: 500, Message: "upstream"}))
	if n := len(checkout.Bodies()); n != 0 {
		t.Fatalf("a provider error sent %d checkout 5xx alerts, want 0", n)
	}

	// A checkout 5xx reaches the checkout channel only.
	p.ProcessResponse(context.Background(), routedRequest("org-a", "checkout-prod", "checkout",
		&models.APIError{Status: 500, Code: "internal_error", Message: "boom"}))
	bodies := checkout.Bodies()
	if len(bodies) != 1 || len(billing.Bodies()) != 0 {
		t.Fatalf("a checkout 500 sent %d checkout and %d billing alerts, want 1 and 0", len(bodies), len(billing.Bodies()))
	}
	var payload map[string]any
	if err := json.Unmarshal([]byte(bodies[0]), &payload); err != nil {
		t.Fatalf("payload is not JSON: %v", err)
	}
	filters, _ := payload["filters"].(map[string]any)
	if filters == nil || filters["status_classes"] == nil || filters["metadata"] == nil {
		t.Fatalf("payload filters = %v, want the rule's metadata and status class filter", payload["filters"])
	}

	// Any request of the billing key reaches the billing channel. (The
	// checkout rule, with its 0s cooldown and its error still in the window,
	// fires again on this evaluation; its channel is not the billing one.)
	p.ProcessResponse(context.Background(), routedRequest("org-a", "billing-prod", "", nil))
	if m := len(billing.Bodies()); m != 1 {
		t.Fatalf("a billing request sent %d billing alerts, want 1", m)
	}
}

func TestStatusClass(t *testing.T) {
	cases := []struct {
		name string
		err  error
		want string
	}{
		{"no error", nil, ""},
		{"gateway refusal", &models.APIError{Status: 403}, "4xx"},
		{"rate limit", &models.APIError{Status: 429}, "4xx"},
		{"gateway failure", &models.APIError{Status: 503}, "5xx"},
		{"provider answer", &models.APIError{Status: 400, ProviderStatus: 400}, "provider"},
		{"provider envelope", &models.APIError{Status: 502, ProviderRejected: true}, "provider"},
		{"provider unreachable", &models.APIError{Status: 502, UpstreamStatus: 502}, "provider"},
		{"client cancelled", context.Canceled, ""},
		{"plain error", errString("dial failed"), "5xx"},
	}
	for _, tc := range cases {
		rc := newTestRC()
		if tc.err != nil {
			rc.Errors = append(rc.Errors, tc.err)
		}
		if got := statusClass(rc); got != tc.want {
			t.Errorf("%s: statusClass = %q, want %q", tc.name, got, tc.want)
		}
	}
}

type errString string

func (e errString) Error() string { return string(e) }

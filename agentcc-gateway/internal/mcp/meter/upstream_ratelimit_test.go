package meter

import "testing"

func TestUpstreamRateLimitClassification(t *testing.T) {
	for _, tc := range []struct {
		name string
		in   Input
		want Class
	}{
		{"upstream", Input{Denied: true, Code: "upstream_rate_limited"}, Class{Outcome: OutcomeError, ErrorClass: "rate_limited", ErrorOrigin: OriginUpstream, ErrorCode: "upstream_rate_limited"}},
		{"gateway", Input{Denied: true, Code: "tool_rate_limited"}, Class{Outcome: OutcomeDenied, ErrorClass: "rate_limited", ErrorOrigin: OriginGateway, ErrorCode: "tool_rate_limited"}},
		{"other upstream", Input{Denied: true, Code: "upstream_error", Attribution: "upstream"}, Class{Outcome: OutcomeError, ErrorClass: "unknown", ErrorOrigin: OriginUpstream, ErrorCode: "upstream_error"}},
		{"timeout", Input{Denied: true, Code: "upstream_error", TimedOut: true}, Class{Outcome: OutcomeTimeout, ErrorClass: "timeout", ErrorOrigin: OriginUpstream, ErrorCode: "upstream_error"}},
		{"network", Input{Denied: true, Code: "upstream_error", Attribution: "network"}, Class{Outcome: OutcomeError, ErrorClass: "network", ErrorOrigin: OriginNetwork, ErrorCode: "upstream_error"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := Classify(tc.in); got != tc.want {
				t.Errorf("got %+v want %+v", got, tc.want)
			}
		})
	}
}

package toolpolicy

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/testutil/toolentries"
)

// Whatever a provider can take an entry for, the policy allows it, also when the policy
// takes out what it does not allow and sends the rest.
func TestThePolicyHoldsForEachFormOfAnEntry(t *testing.T) {
	for _, policy := range []config.ToolPolicyConfig{
		{Enabled: true, DefaultAction: "reject", Allow: []string{toolentries.Allowed}},
		{Enabled: true, DefaultAction: "strip", Allow: []string{toolentries.Allowed}},
		{Enabled: true, DefaultAction: "reject", Deny: []string{toolentries.Other}},
		{Enabled: true, DefaultAction: "strip", Deny: []string{toolentries.Other}},
		{Enabled: true, DefaultAction: "reject", Deny: []string{"web_search", "custom"}},
	} {
		plugin := New(policy, nil)
		sent := 0
		for _, entry := range toolentries.Entries() {
			rc := requestWithTools(t, "["+entry+"]")
			result := plugin.ProcessRequest(context.Background(), rc)
			if result.Error == nil {
				for _, tool := range rc.Request.Tools {
					sent++
					raw, _ := json.Marshal(tool)
					for _, read := range toolentries.Readings(raw) {
						allowed := len(policy.Allow) == 0 || read.Name == toolentries.Allowed
						for _, denied := range policy.Deny {
							allowed = allowed && read.Name != denied && read.Type != denied
						}
						if !allowed {
							t.Errorf("allow %v, deny %v sends %s, which can be %+v", policy.Allow, policy.Deny, raw, read)
						}
					}
				}
			}
			rc.Release()
		}
		if sent == 0 {
			t.Errorf("allow %v, deny %v sends nothing", policy.Allow, policy.Deny)
		}
	}
}

func TestAnEntryWithVeryManyMembers(t *testing.T) {
	plugin := New(config.ToolPolicyConfig{Enabled: true, DefaultAction: "strip", Deny: []string{toolentries.Other}}, nil)
	rc := requestWithTools(t, "["+toolentries.Large(200_000)+"]")
	defer rc.Release()
	started := time.Now()
	if got := plugin.ProcessRequest(context.Background(), rc); got.Error == nil || got.Error.Code != "contradictory_tool" || time.Since(started) > 20*time.Second {
		t.Errorf("%+v after %s", got.Error, time.Since(started))
	}
	many := requestWithTools(t, "["+strings.Repeat(`{"type":"custom","custom":{"name":"get_weather"}},`, 41_000)+`{"type":"function","function":{"name":"get_weather"}}]`)
	defer many.Release()
	if got := plugin.ProcessRequest(context.Background(), many); got.Error == nil || got.Error.Code != "contradictory_tool" {
		t.Errorf("41,000 custom tools: %+v", got.Error)
	}
	ended, end := context.WithCancel(context.Background())
	end()
	if got := plugin.ProcessRequest(ended, rc); got.Error == nil || got.Error.Code == "contradictory_tool" {
		t.Errorf("after the end of the request: %+v", got.Error)
	}
}

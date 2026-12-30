package toolpolicy_test

import (
	"context"
	"encoding/json"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/toolpolicy"
	"github.com/futureagi/agentcc-gateway/internal/translation/anthropic"
)

// A provider of another API gets the long tool names of a Messages client shortened. The
// lists of a policy have the names that the client declares.
func TestPolicyGoesByTheDeclaredNameOfATranslatedTool(t *testing.T) {
	start := strings.Repeat("documents_", 7)
	search, remove := start+"search", start+"delete"
	for _, tc := range []struct {
		name        string
		allow, deny []string
		keyDeny     string
		stay        []string
		refused     string // the name in the refusal, when the policy rejects
	}{
		{"one denied", nil, []string{remove}, "", []string{search, "look"}, remove},
		{"denied for the key", nil, nil, remove, []string{search, "look"}, remove},
		{"both denied", nil, []string{search, remove}, "", []string{"look"}, search},
		{"one allowed", []string{search}, nil, "", []string{search}, remove},
		{"all allowed", []string{search, remove, "look"}, nil, "", []string{search, remove, "look"}, ""},
		{"another denied", nil, []string{start + "update"}, "", []string{search, remove, "look"}, ""},
	} {
		for _, action := range []string{"strip", "reject"} {
			t.Run(tc.name+"/"+action, func(t *testing.T) {
				req, _, err := anthropic.New().RequestToCanonical([]byte(`{"model":"m","max_tokens":9,"tool_choice":{"type":"tool","name":"` + remove + `"},
					"tools":[{"name":"` + search + `","input_schema":{}},{"name":"` + remove + `","input_schema":{}},{"name":"look","input_schema":{}}],
					"messages":[{"role":"user","content":"hi"}]}`))
				if err != nil {
					t.Fatal(err)
				}
				rc := models.AcquireRequestContext()
				defer rc.Release()
				rc.Request = req
				if tc.keyDeny != "" {
					rc.Metadata["auth_denied_tools"] = tc.keyDeny
				}
				p := toolpolicy.New(config.ToolPolicyConfig{Enabled: true, Allow: tc.allow, Deny: tc.deny, DefaultAction: action}, nil)
				res := p.ProcessRequest(context.Background(), rc)
				if action == "reject" && tc.refused != "" {
					if res.Error == nil || !strings.Contains(res.Error.Error(), tc.refused) {
						t.Fatalf("the refusal is %v, want one of %s", res.Error, tc.refused)
					}
					return
				}
				if res.Error != nil {
					t.Fatal(res.Error)
				}
				var stay []string
				for _, tool := range rc.Request.Tools {
					name := tool.DeclaredName
					if name == "" {
						name = tool.Function.Name
					}
					stay = append(stay, name)
				}
				if !slices.Equal(stay, tc.stay) {
					t.Errorf("the tools %v stay, want %v", stay, tc.stay)
				}
				if _, chosen := models.NamedToolChoice(rc.Request.ToolChoice); chosen != slices.Contains(tc.stay, remove) {
					t.Errorf("tool_choice is %s with the tools %v", rc.Request.ToolChoice, stay)
				}
				if tools, err := json.Marshal(rc.Request.Tools); err != nil || strings.Contains(string(tools), start) {
					t.Errorf("the provider gets a declared name: %s, %v", tools, err)
				}
			})
		}
	}
}

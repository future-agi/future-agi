package mcp

import (
	"errors"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

// The tools that another route is told of are those that the MCP endpoint offers the
// same key: its organization's, less what a rule, the key or the virtual server
// leaves out. In search mode they are the tools and not the meta-tools.
func TestOfferedToolsAreThoseOfTheMCPEndpoint(t *testing.T) {
	const desk = `{"mcp":{"enabled":true,"access":{"default":"allow"},"servers":{"github":{"url":"https://fixture.invalid"}},"virtual_servers":{"desk":{"id":"vs_desk","members":["github"],"mode":"MODE","tools":{"exclude":["github/hidden"]},"access":{"default_for_org":true,"rules":[{"match":{},"deny":["github/denied"]}]}}}}}`
	for name, tc := range map[string]struct {
		key, mode string
		want      []string
	}{
		"a key of the organization":            {"synthetic-open", "direct", []string{"github__read", "github__write"}},
		"in search mode":                       {"synthetic-open", "search", []string{"github__read", "github__write"}},
		"a key that may use one tool":          {"synthetic-reader-fixture", "direct", []string{"github__read"}},
		"a key of an organization without any": {"synthetic-lonely", "direct", []string{}},
		"no key":                               {"", "direct", []string{}},
		"a key that nobody has":                {"synthetic-unknown", "direct", []string{}},
	} {
		t.Run(name, func(t *testing.T) {
			s, _, ten, _ := servedFixture(t)
			ten.snapshots["org-a"] = orgConfig(t, strings.Replace(desk, "MODE", tc.mode, 1))
			s.SetIdentity(Identity{Keys: auth.NewKeyStore(config.AuthConfig{Keys: []config.AuthKeyConfig{
				{Name: "open", Key: "synthetic-open", Metadata: map[string]string{"org_id": "org-a"}},
				{Name: "reader", Key: "synthetic-reader-fixture", Metadata: map[string]string{"org_id": "org-a"}, AllowedTools: []string{"github__read"}},
				{Name: "lonely", Key: "synthetic-lonely", Metadata: map[string]string{"org_id": "org-c"}},
			}})})
			r := httptest.NewRequest("POST", "/v1/tools/search", nil)
			if tc.key != "" {
				r.Header.Set("Authorization", "Bearer "+tc.key)
			}
			offered, err := s.OfferedTools(r)
			if err != nil && !errors.Is(err, ErrOfferedUnknown) || err != nil && len(tc.want) > 0 {
				t.Fatal(err)
			}
			got := []string{}
			for _, o := range offered {
				got = append(got, o.Name)
				if o.ServerID != "github" {
					t.Errorf("%s is of server %q", o.Name, o.ServerID)
				}
			}
			if !reflect.DeepEqual(got, tc.want) {
				t.Errorf("offered %v, want %v", got, tc.want)
			}
		})
	}
}

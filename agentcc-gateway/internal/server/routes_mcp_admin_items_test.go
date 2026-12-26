package server

import (
	"encoding/json"
	"maps"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

// What the lists of an org answer can be opened, one by one, or a rule says why not.

const itemURL = ".test/mcp"

// newItemServer has an upstream http://<name>.test/mcp for each name, which
// lists one resource and one prompt that say the name. Virtual servers read
// the pools, as the wiring installs them.
func newItemServer(t *testing.T, names ...string) *Server {
	t.Helper()
	return newItemServerWith(t, map[string]*adminUpstream{}, names...)
}

// newItemServerWith is newItemServer with upstreams of the test's beside.
func newItemServerWith(t *testing.T, upstreams map[string]*adminUpstream, names ...string) *Server {
	t.Helper()
	for _, name := range names {
		upstreams["http://"+name+itemURL] = &adminUpstream{
			resources: map[string]string{"file:///guide": name},
			prompts:   map[string]string{"greet": "Hello from " + name},
		}
	}
	srv := newTenancyServer(t, upstreams)
	srv.MCP().Registry().SetOrgSource(func(orgID string) mcp.MemberSource {
		_, pool, err := srv.MCP().Tenancy().Resolve(orgID)
		if err != nil {
			return nil
		}
		return mcp.PoolMembers(pool, srv.MCP().Registry().Separator())
	})
	return srv
}

// openItems opens each listed item by its ref, through the virtual server that
// vs names for its server, and answers with the text of each, or with the code
// and the rule of its refusal.
func openItems(t *testing.T, srv *Server, org string, vs map[string]string) map[string]string {
	t.Helper()
	answer := func(method, path string, body, out any) {
		t.Helper()
		sent, _ := json.Marshal(body)
		w := serve(srv, method, path, string(sent), "Bearer mcp-admin")
		if err := json.Unmarshal(w.Body.Bytes(), out); err != nil || w.Code != http.StatusOK {
			t.Fatalf("%s %s %s = %d %s", method, path, sent, w.Code, w.Body.String())
		}
	}
	var list struct {
		Resources []mcp.AdminResource `json:"resources"`
		Prompts   []mcp.AdminPrompt   `json:"prompts"`
	}
	answer("GET", "/-/mcp/resources?org_id="+org, nil, &list)
	answer("GET", "/-/mcp/prompts?org_id="+org, nil, &list)
	got := map[string]string{}
	for _, item := range list.Resources {
		var res mcp.AdminReadResourceResult
		answer("POST", "/-/mcp/resources/read", map[string]string{"org_id": org, "vs": vs[item.ServerID], "uri": item.Ref}, &res)
		text := res.Code + " " + res.Rule
		if len(res.Contents) == 1 {
			text = res.Contents[0].Text
		}
		got["resource "+item.ServerID] = text
	}
	for _, item := range list.Prompts {
		var res mcp.AdminGetPromptResult
		answer("POST", "/-/mcp/prompts/get", map[string]string{"org_id": org, "vs": vs[item.ServerID], "name": item.Ref}, &res)
		text := res.Code + " " + res.Rule
		if len(res.Messages) == 1 {
			text = res.Messages[0].Content.Text
		}
		got["prompt "+item.ServerID] = text
	}
	return got
}

// opened is what openItems answers when each server's items open.
func opened(servers ...string) map[string]string {
	want := map[string]string{}
	for _, server := range servers {
		want["resource "+server], want["prompt "+server] = server, "Hello from "+server
	}
	return want
}

func refused(rule string, servers ...string) map[string]string {
	want := map[string]string{}
	for _, server := range servers {
		want["resource "+server], want["prompt "+server] = "resource_not_found "+rule, "prompt_not_found "+rule
	}
	return want
}

func with(all ...map[string]string) map[string]string {
	want := map[string]string{}
	for _, one := range all {
		maps.Copy(want, one)
	}
	return want
}

func TestMCPAdminOpensEachListedItem(t *testing.T) {
	srv := newItemServer(t, "docs", "wiki", "shelf")
	const (
		docs  = `"docs":{"url":"http://docs.test/mcp"}`
		wiki  = `"wiki":{"url":"http://wiki.test/mcp"}`
		shelf = `"shelf":{"url":"http://shelf.test/mcp","catalog_ref":"shelf/shelf-mcp@1.0.0"}`
		// The connector's own virtual server, as the catalog writes it.
		own   = `"shelf":{"id":"vs_01M5FQ2V9W0KXH6ZJ3E4R7T8NA","members":["shelf"]}`
		allow = `"access":{"default":"allow"},`
	)
	desk := func(rest string) string {
		return `"desk":{"access":{"default_for_org":true},` + rest + `}`
	}
	through := map[string]string{"shelf": "vs_01M5FQ2V9W0KXH6ZJ3E4R7T8NA"}
	for name, tc := range map[string]struct {
		access, servers, virtual string
		vs, want                 map[string]string
	}{
		"access default allow": {access: allow, servers: docs + "," + wiki, want: opened("docs", "wiki")},
		"no access default stored: the admin reads, as it may call every tool": {
			servers: docs + "," + wiki, want: opened("docs", "wiki"),
		},
		"access default deny": {
			access: `"access":{"default":"deny"},`, servers: docs + "," + wiki,
			want: refused("access.default", "docs", "wiki"),
		},
		"a connector, through its own virtual server": {
			servers: docs + "," + shelf, virtual: own, vs: through, want: opened("docs", "shelf"),
		},
		"a connector, with no virtual server named": {
			servers: docs + "," + shelf, virtual: own,
			want: with(opened("docs"), refused("virtual_server.members", "shelf")),
		},
		"a server outside the default virtual server": {
			servers: docs + "," + wiki, virtual: desk(`"members":["docs"]`),
			want: with(opened("docs"), refused("virtual_server.members", "wiki")),
		},
		"flat names": {servers: docs, virtual: desk(`"members":["docs"],"naming":"flat"`), want: opened("docs")},
		"flat names: one prompt of two has the name": {
			servers: docs + "," + wiki, virtual: desk(`"members":["docs","wiki"],"naming":"flat"`),
			want: with(opened("docs", "wiki"), map[string]string{"prompt wiki": "prompt_not_found virtual_server.naming"}),
		},
		"a member that is an account of the server": {
			servers: docs, virtual: desk(`"members":["docs@work"]`), want: opened("docs"),
		},
		"an account label that no name can carry": {
			servers: docs, virtual: desk(`"members":["docs@a__b"]`),
			want: refused("virtual_server.account_label", "docs"),
		},
		"a rule for one account of two": {
			servers: docs, virtual: `"desk":{"access":{"default_for_org":true,"rules":[{"deny":["docs@home/*"]}]},"members":["docs@home","docs@work"]}`,
			want: opened("docs"),
		},
		"a rule for the server": {
			servers: docs, virtual: `"desk":{"access":{"default_for_org":true,"rules":[{"deny":["docs/*"]}]},"members":["docs@home","docs@work"]}`,
			want: refused("access.rules[0]", "docs"),
		},
	} {
		t.Run(name, func(t *testing.T) {
			virtual := ""
			if tc.virtual != "" {
				virtual = `,"virtual_servers":{` + tc.virtual + `}`
			}
			putOrg(t, srv, "org-a", `{"mcp":{"enabled":true,`+tc.access+`"servers":{`+tc.servers+`}`+virtual+`}}`)
			if got := openItems(t, srv, "org-a", tc.vs); !maps.Equal(got, tc.want) {
				t.Errorf("got  %v\nwant %v", got, tc.want)
			}
		})
	}
}

// Names that differ only in signs that an exposed name does not have, or only in
// capitals, are one name for the gateway. The prompt that is served opens, each
// other one says why it does not, and none shows the text of another.
func TestMCPAdminOpensPromptsWithLikeNames(t *testing.T) {
	groups := [][]string{{"sum up now", "sum up/now", "sum_up_now"}, {"Report", "report"}, {"要約", "翻訳", "検索"}, {"alone here"}}
	prompts := map[string]string{}
	for _, group := range groups {
		for _, name := range group {
			prompts[name] = "text of " + name
		}
	}
	srv := newItemServerWith(t, map[string]*adminUpstream{"http://wiki.test/mcp": {prompts: prompts}})
	for _, naming := range []string{"prefixed", "flat"} {
		t.Run(naming, func(t *testing.T) {
			// Prefixed names do not tell two prompts of one server apart either.
			const rule = "virtual_server.same_name"
			putOrg(t, srv, "org-"+naming, `{"mcp":{"enabled":true,"access":{"default":"allow"},"servers":{"wiki":{"url":"http://wiki.test/mcp"}},
				"virtual_servers":{"desk":{"members":["wiki"],"naming":"`+naming+`","access":{"default_for_org":true}}}}}`)
			var list struct {
				Prompts []mcp.AdminPrompt `json:"prompts"`
			}
			if err := json.Unmarshal(serve(srv, "GET", "/-/mcp/prompts?org_id=org-"+naming, "", "Bearer mcp-admin").Body.Bytes(), &list); err != nil {
				t.Fatal(err)
			}
			open := func(ref string) string {
				var res mcp.AdminGetPromptResult
				body, _ := json.Marshal(map[string]string{"org_id": "org-" + naming, "name": ref})
				if err := json.Unmarshal(serve(srv, "POST", "/-/mcp/prompts/get", string(body), "Bearer mcp-admin").Body.Bytes(), &res); err != nil {
					t.Fatal(err)
				}
				if len(res.Messages) == 1 {
					return res.Messages[0].Content.Text
				}
				return res.Code + " " + res.Rule
			}
			got, refs := map[string]string{}, map[string]bool{}
			for _, p := range list.Prompts {
				got[p.Name], refs[p.Ref] = open(p.Ref), true
			}
			if len(got) != len(prompts) || len(refs) != len(prompts) {
				t.Fatalf("%d prompts with %d refs, want %d of each", len(got), len(refs), len(prompts))
			}
			for _, group := range groups {
				served := 0
				for _, name := range group {
					if got[name] == prompts[name] {
						served++
					} else if got[name] != "prompt_not_found "+rule {
						t.Errorf("%s answers %q, want its own text or %s", name, got[name], rule)
					}
				}
				if served != 1 {
					t.Errorf("%d of %q open, want the one that is served", served, group)
				}
			}
			// The exposed name, which three of them have, opens the served one.
			if naming == "prefixed" && !strings.HasPrefix(open("wiki__sum_up_now"), "text of sum") {
				t.Errorf("wiki__sum_up_now answers %q, want the served prompt", open("wiki__sum_up_now"))
			}
		})
	}
}

// With flat names a prompt that another server has too is told to take prefixed ones.
func TestMCPAdminTellsFlatNamesOfTwoServersApart(t *testing.T) {
	greet := &adminUpstream{prompts: map[string]string{"greet": "text of greet"}}
	srv := newItemServerWith(t, map[string]*adminUpstream{"http://wiki.test/mcp": greet, "http://docs.test/mcp": greet})
	for naming, want := range map[string]string{"prefixed": `"text":"text of greet"`, "flat": `"rule":"virtual_server.naming"`} {
		putOrg(t, srv, "org-"+naming, `{"mcp":{"enabled":true,"access":{"default":"allow"},"servers":{"wiki":{"url":"http://wiki.test/mcp"},"docs":{"url":"http://docs.test/mcp"}},
			"virtual_servers":{"desk":{"members":["wiki","docs"],"naming":"`+naming+`","access":{"default_for_org":true}}}}}`)
		body := serve(srv, "POST", "/-/mcp/prompts/get", `{"org_id":"org-`+naming+`","name":"wiki__greet"}`, "Bearer mcp-admin").Body.String()
		if !strings.Contains(body, want) {
			t.Errorf("with %s names wiki__greet answers %s, want %s", naming, body, want)
		}
	}
}

// A virtual server is one of the org's own, and what no server lists is not there.
func TestMCPAdminOpensNothingElse(t *testing.T) {
	srv := newItemServer(t, "docs", "wiki")
	put := func(org, id, server string) {
		putOrg(t, srv, org, `{"mcp":{"enabled":true,"access":{"default":"allow"},"servers":{"docs":{"url":"http://`+server+`.test/mcp"}},
			"virtual_servers":{"own":{"id":"`+id+`","members":["docs"]}}}}`)
	}
	put("org-a", "vs_01M5FQ2V9W0KXH6ZJ3E4R7T8NA", "docs")
	put("org-b", "vs_01M5FQ2V9W0KXH6ZJ3E4R7T8NB", "wiki")
	const guide, greet = `"uri":"mcp://docs/file:///guide"`, `"name":"docs__greet"`
	for _, tc := range []struct {
		path, body string
		status     int
		want       string
	}{
		{"resources/read", `{"org_id":"org-a","vs":"vs_01M5FQ2V9W0KXH6ZJ3E4R7T8NA",` + guide + `}`, 200, `"text":"docs"`},
		{"resources/read", `{"org_id":"org-b",` + guide + `}`, 200, `"text":"wiki"`},
		{"resources/read", `{"org_id":"org-a","uri":"file:///guide"}`, 200, `"text":"docs"`},
		{"prompts/get", `{"org_id":"org-a","name":"greet"}`, 200, `Hello from docs`},
		{"resources/read", `{"org_id":"org-a","vs":"vs_01M5FQ2V9W0KXH6ZJ3E4R7T8NB",` + guide + `}`, 404, "virtual server"},
		{"prompts/get", `{"org_id":"org-a","vs":"vs_01M5FQ2V9W0KXH6ZJ3E4R7T8NB",` + greet + `}`, 404, "virtual server"},
		{"resources/read", `{"org_id":"org-a","uri":"file:///nothing"}`, 200, `"code":"resource_not_found"`},
		{"prompts/get", `{"org_id":"org-a","name":"nothing"}`, 200, `"code":"prompt_not_found"`},
	} {
		w := serve(srv, "POST", "/-/mcp/"+tc.path, tc.body, "Bearer mcp-admin")
		if w.Code != tc.status || !strings.Contains(w.Body.String(), tc.want) || strings.Contains(w.Body.String(), `"rule"`) {
			t.Errorf("%s %s = %d %s, want %d with %s and no rule", tc.path, tc.body, w.Code, w.Body.String(), tc.status, tc.want)
		}
	}
}

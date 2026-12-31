package restmcp

import (
	"encoding/json"
	"net/http"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

const discordPath = "/discord/mcp"

var discordOnce struct {
	sync.Once
	app *manifest.App
}

// discordCatalog is the repository's Discord app alone. The whole catalog is
// read once for all of these tests, which change only copies of its records.
func discordCatalog(t *testing.T) *manifest.Catalog {
	t.Helper()
	discordOnce.Do(func() {
		if cat, err := loadRepoCatalog(t); err == nil {
			discordOnce.app = cat.Records.App("discord")
		}
	})
	if discordOnce.app == nil {
		t.Fatal("the catalog did not load, or has no discord app")
	}
	return &manifest.Catalog{Apps: []*manifest.App{discordOnce.app}}
}

func discordRuntime(t *testing.T, h http.HandlerFunc) (*vendorFake, *runtimeUnder) {
	t.Helper()
	cat := discordCatalog(t)
	fake := newVendorFake(t, h)
	return fake, startRuntime(t, []*App{compileOne(t, cat, "discord")}, map[string]string{"https://discord.com": fake.URL})
}

func toolNames(t *testing.T, r rpcReply) map[string]bool {
	t.Helper()
	var page struct {
		Tools []struct {
			Name string `json:"name"`
		} `json:"tools"`
	}
	if r.Status != http.StatusOK || r.Error != nil || json.Unmarshal(r.Result, &page) != nil {
		t.Fatalf("tools/list answered HTTP %d: %s", r.Status, r.Raw)
	}
	names := map[string]bool{}
	for _, tool := range page.Tools {
		names[tool.Name] = true
	}
	return names
}

// Discord's bot token and a person's OAuth token share /discord/mcp. The
// Authorization scheme alone picks the provider, and each credential reaches
// only its own provider's tools, under its own scheme.
func TestDiscordBotAndOAuthShareOnePath(t *testing.T) {
	fake, rt := discordRuntime(t, jsonAnswer(http.StatusOK, map[string]any{
		"id": "110022003300440055", "username": "ada", "global_name": "Ada", "email": "ada@example.test", "bot": false}))
	list := `{"jsonrpc":"2.0","id":1,"method":"tools/list"}`
	call := func(tool, authorization string) rpcReply {
		return rt.post(t, discordPath, `{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"`+tool+`","arguments":{}}}`,
			"Authorization", authorization)
	}

	bot := toolNames(t, rt.post(t, discordPath, list, "Authorization", "Bot bot-token-1234"))
	if !bot["get_current_bot_user"] || !bot["list_messages"] || bot["get_current_user"] {
		t.Fatalf("a bot token lists %v", bot)
	}
	user := toolNames(t, rt.post(t, discordPath, list, "Authorization", "Bearer user-token-1234"))
	want := []string{"get_current_user", "list_my_guilds", "get_my_guild_member", "list_my_connections"}
	if len(user) != len(want) {
		t.Fatalf("a person's token lists %v, want %v", user, want)
	}
	for _, name := range want {
		if !user[name] {
			t.Fatalf("a person's token lists %v, want %v", user, want)
		}
	}

	res := decodeCall(t, call("get_current_user", "bearer user-token-1234"))
	if res.IsError || !strings.Contains(res.text(), "Ada") {
		t.Fatalf("get_current_user = %+v", res)
	}
	if strings.Contains(res.text(), "ada@example.test") {
		t.Fatal("get_current_user returned an email address")
	}
	decodeCall(t, call("get_current_bot_user", "Bot bot-token-1234"))
	got := fake.requests()
	if len(got) != 2 || got[0].Path != "/api/v10/users/@me" ||
		got[0].Header.Get("Authorization") != "Bearer user-token-1234" || got[1].Header.Get("Authorization") != "Bot bot-token-1234" {
		t.Fatalf("the vendor saw %+v", got)
	}

	// Neither credential reaches the other provider's tools.
	for tool, authorization := range map[string]string{
		"list_messages": "Bearer user-token-1234", "get_my_guild_member": "Bot bot-token-1234"} {
		if r := call(tool, authorization); r.Error == nil || !strings.Contains(r.Error.Message, "unknown tool") {
			t.Errorf("%s with the other provider's credential answered %s", tool, r.Raw)
		}
	}
	// A malformed bearer is refused, never passed on as a bot credential.
	for _, authorization := range []string{"Bearer", "Bearer ", "Bearer a b", "Bearer two\ttokens"} {
		if r := rt.post(t, discordPath, list, "Authorization", authorization); r.Status != http.StatusUnauthorized {
			t.Errorf("%q answered HTTP %d", authorization, r.Status)
		}
	}
	if r := rt.post(t, discordPath, list); r.Status != http.StatusUnauthorized {
		t.Errorf("no credential answered HTTP %d", r.Status)
	}
	if n := len(fake.requests()); n != 2 {
		t.Errorf("a refused request reached the vendor (%d calls)", n)
	}
}

// The path has two tool lists, so neither may be cached for another caller.
func TestSharedPathToolListIsPrivate(t *testing.T) {
	app := compileOne(t, discordCatalog(t), "discord")
	if !app.sharesPath() || app.oauth == nil || app.oauth.Provider != "oauth" || app.Provider != "futureagi-rest" {
		t.Fatalf("discord compiled as %s with sibling %+v", app.Provider, app.oauth)
	}
	if app.hash == app.oauth.hash {
		t.Fatal("the two tool lists share a cursor hash")
	}
}

// siblingCatalog is Discord's app with its api_key part changed by edit, its
// two providers in the order given.
func siblingCatalog(t *testing.T, oauthFirst bool, edit func(*manifest.Provider)) *manifest.Catalog {
	t.Helper()
	src := discordCatalog(t).App("discord")
	key, oauth := *src.Provider("futureagi-rest"), *src.Provider("oauth")
	key.Auth.CredentialParts = append([]manifest.CredentialPart(nil), key.Auth.CredentialParts...)
	if edit != nil {
		edit(&key)
	}
	app := *src
	app.Providers = []*manifest.Provider{&key, &oauth}
	if oauthFirst {
		app.Providers = []*manifest.Provider{&oauth, &key}
	}
	return &manifest.Catalog{Apps: []*manifest.App{&app}}
}

func TestOAuthSiblingOnlyWhenTheSchemeTellsThemApart(t *testing.T) {
	for _, tc := range []struct {
		name string
		edit func(*manifest.Provider)
		ok   bool
	}{
		{"own scheme", nil, true},
		{"bearer key", func(p *manifest.Provider) { p.Auth.CredentialParts[0].Prefix = "Bearer " }, false},
		{"bearer key, other case", func(p *manifest.Provider) { p.Auth.CredentialParts[0].Prefix = "bearer " }, false},
		{"no scheme", func(p *manifest.Provider) { p.Auth.CredentialParts[0].Prefix = "" }, false},
		{"scheme without a space", func(p *manifest.Provider) { p.Auth.CredentialParts[0].Prefix = "Bot" }, false},
		{"another header", func(p *manifest.Provider) {
			p.Auth.CredentialParts[0].Name, p.Auth.CredentialParts[0].Prefix = "X-Api-Key", ""
		}, false},
	} {
		for _, oauthFirst := range []bool{false, true} {
			apps, err := Compile(siblingCatalog(t, oauthFirst, tc.edit))
			switch {
			case tc.ok && (err != nil || len(apps) != 1 || apps[0].Provider != "futureagi-rest" || apps[0].oauth == nil):
				t.Errorf("%s (oauth first %v): apps %v, err %v", tc.name, oauthFirst, apps, err)
			case !tc.ok && (err == nil || !strings.Contains(err.Error(), "is already served by")):
				t.Errorf("%s (oauth first %v) compiled: %v", tc.name, oauthFirst, err)
			}
		}
	}
	// A third provider on the path is refused, a second OAuth one included.
	cat := siblingCatalog(t, false, nil)
	again := *cat.Apps[0].Providers[1]
	again.ID = "oauth-two"
	cat.Apps[0].Providers = append(cat.Apps[0].Providers, &again)
	if _, err := Compile(cat); err == nil {
		t.Error("two oauth2 providers share one path")
	}
}

// Only the bot provider's own scheme reaches the bot provider, which sends the
// header on to Discord as given. Every other Authorization is the OAuth
// sibling's, which refuses what is not a well-formed bearer token, so no
// spelling of a person's token is forwarded as a bot credential.
func TestSharedPathAuthorizationRouting(t *testing.T) {
	const list = `{"jsonrpc":"2.0","id":1,"method":"tools/list"}`
	call := func(tool string) string {
		return `{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"` + tool + `","arguments":{}}}`
	}
	for _, tc := range []struct {
		name, authorization, provider string
		served                        bool
	}{
		{"bearer", "Bearer user-token-1234", "oauth", true},
		{"bearer, lower case", "bearer user-token-1234", "oauth", true},
		{"bot", "Bot bot-token-1234", "futureagi-rest", true},
		{"bot, lower case", "bot bot-token-1234", "futureagi-rest", true},
		{"no credential", "", "futureagi-rest", false},
		{"bearer and a tab", "Bearer\tuser-token-1234", "oauth", false},
		{"lower-case bearer and a tab", "bearer\tuser-token-1234", "oauth", false},
		{"bearer, a tab and a space", "Bearer\t user-token-1234", "oauth", false},
		{"bearer, a space and a tab", "Bearer \tuser-token-1234", "oauth", false},
		{"bare bearer", "Bearer", "oauth", false},
		{"bare lower-case bearer", "bearer", "oauth", false},
		{"bearer and spaces", "Bearer   ", "oauth", false},
		{"bearer and a colon", "Bearer:user-token-1234", "oauth", false},
		{"bearer and a comma", "Bearer,user-token-1234", "oauth", false},
		{"bearer and a no-break space", "Bearer\u00a0user-token-1234", "oauth", false},
		{"a token with no scheme", "user-token-1234", "oauth", false},
		{"another scheme", "Basic dXNlcjp0b2tlbg==", "oauth", false},
		{"bot and a tab", "Bot\tbot-token-1234", "oauth", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fake, rt := discordRuntime(t, jsonAnswer(http.StatusOK, map[string]any{"id": "110022003300440055", "username": "ada"}))
			var headers []string
			req, _ := http.NewRequest(http.MethodPost, discordPath, nil)
			if tc.authorization != "" {
				headers = []string{"Authorization", tc.authorization}
				req.Header.Set("Authorization", tc.authorization)
			}
			if got := compileOne(t, discordCatalog(t), "discord").forRequest(req).Provider; got != tc.provider {
				t.Fatalf("routed to %s, want %s", got, tc.provider)
			}
			if !tc.served {
				for _, body := range []string{list, call("get_current_bot_user"), call("get_current_user")} {
					if r := rt.post(t, discordPath, body, headers...); r.Status != http.StatusUnauthorized {
						t.Errorf("answered HTTP %d: %s", r.Status, r.Raw)
					}
				}
				if got := fake.requests(); len(got) != 0 {
					t.Fatalf("a refused credential reached Discord: %+v", got)
				}
				return
			}
			tool, want := "get_current_user", "Bearer user-token-1234"
			if tc.provider != "oauth" {
				tool, want = "get_current_bot_user", tc.authorization
			}
			if res := decodeCall(t, rt.post(t, discordPath, call(tool), headers...)); res.IsError {
				t.Fatalf("%s = %+v", tool, res)
			}
			if got := fake.requests(); len(got) != 1 || got[0].Header.Get("Authorization") != want {
				t.Fatalf("Discord saw %+v, want one call with %q", got, want)
			}
		})
	}
}

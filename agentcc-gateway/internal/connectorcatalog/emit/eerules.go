package emit

import (
	"errors"
	"fmt"
	"net"
	"net/url"
	"regexp"
	"slices"
	"strings"
	"unicode"
	"unicode/utf16"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/bundle/canonjson"
)

// EE's settings-file rules, as Omega EE reads OMEGA_INTEGRATIONS_APPS_FILE
// at boot (packages/server/src/workspace/integrations/apps.ts,
// readSettingsApps and settingsApp, at 49321478e4).
var (
	eeAppID      = regexp.MustCompile(`^[a-z][a-z0-9-]{1,39}$`)
	eeEnvPrefix  = regexp.MustCompile(`^OMEGA_INTEGRATION_[A-Z0-9_]{2,40}$`)
	eeCategories = []string{"productivity", "developer", "communication", "data", "research"}
	eeGroups     = []string{"google", "microsoft", "other"}
)

const eeMaxText = 200 // MAX_TEXT, in UTF-16 units as JavaScript counts

// eeDefinitionKeys are IntegrationAppDefinition's members, and
// eeOAuthKeys IntegrationOAuthSpec's (types.ts:24-48 at 49321478e4).
var (
	eeDefinitionKeys = []string{"id", "name", "description", "category", "group", "oauth", "mcpUrl", "envPrefix", "source"}
	eeOAuthKeys      = []string{"authorizeUrl", "tokenUrl", "scopes", "pkce", "tokenBody", "clientAuth", "extraAuthorizeParams"}
)

// CheckEESettingsFile reads data as EE reads its settings file and refuses
// what would stop EE's boot: anything but {"apps": [...]} with at most 64
// apps, an id twice, and per app EE's rules for text, ids, categories,
// groups, env prefixes and HTTPS endpoints. It also refuses what EE would
// read differently from what the file states, so the file means exactly
// what EE does with it: text with spaces EE trims, a non-boolean pkce, a
// tokenBody or clientAuth EE would replace with its default, a member EE
// ignores, and an MCP URL EE would list as missing because it is not a
// public host (contactableMcpEndpoint, apps.ts:157-172).
func CheckEESettingsFile(data []byte) error {
	v, err := canonjson.Parse(data)
	if err != nil {
		return fmt.Errorf("EE settings file: EE could not read it as JSON: %w", err)
	}
	obj, _ := v.(canonjson.Object)
	raw, _ := mustGetMember(obj, "apps")
	apps, ok := raw.([]any)
	if obj == nil || !ok || len(apps) > EEMaxSettingsApps {
		return fmt.Errorf(`EE settings file: must hold {"apps": [...]} with at most %d apps`, EEMaxSettingsApps)
	}
	var errs []error
	seen := map[string]bool{}
	for i, app := range apps {
		id, err := checkEEApp(app, true)
		if err != nil {
			errs = append(errs, fmt.Errorf("EE settings file app %d: %w", i+1, err))
			continue
		}
		if seen[id] {
			errs = append(errs, fmt.Errorf("EE settings file lists app %q twice", id))
		}
		seen[id] = true
	}
	return errors.Join(errs...)
}

// checkEEDefinition holds an ee-apps.json entry to IntegrationAppDefinition:
// EE's rules for each member, and source "built-in".
func checkEEDefinition(def canonjson.Object) error {
	if _, err := checkEEApp(def, false); err != nil {
		return err
	}
	if s, _ := mustGetMember(def, "source"); s != "built-in" {
		return errors.New(`source must be "built-in"`)
	}
	return nil
}

// checkEEApp applies settingsApp's rules to one app and returns its id. In
// a settings file group and envPrefix may be absent, mcpUrl is required and
// source absent; in a definition all but mcpUrl are present.
func checkEEApp(raw any, settings bool) (string, error) {
	app, ok := raw.(canonjson.Object)
	if !ok {
		return "", errors.New("must be an object")
	}
	return checkEEAppFields(app, settings, false)
}

// checkEEAppFields is checkEEApp for an object; keyOnly skips the oauth rules
// and requires the mcpUrl, for a v2 app EE reaches only through its API key.
func checkEEAppFields(app canonjson.Object, requireURL, keyOnly bool) (string, error) {
	var errs []error
	fail := func(format string, args ...any) { errs = append(errs, fmt.Errorf(format, args...)) }
	for _, m := range app {
		if !slices.Contains(eeDefinitionKeys, m.Key) || (requireURL && !keyOnly && m.Key == "source") {
			fail("member %q is not one EE reads", m.Key)
		}
	}
	text := func(key string, required bool) (string, bool) {
		v, present := mustGetMember(app, key)
		if !present {
			if required {
				fail("%q must be short text", key)
			}
			return "", false
		}
		s, ok := v.(string)
		switch {
		case !ok || jsTrim(s) == "" || len(utf16.Encode([]rune(s))) > eeMaxText:
			fail("%q must be short text", key)
		case jsTrim(s) != s:
			fail("%q has spaces at an end, which EE trims", key)
		}
		return s, ok
	}
	settings := requireURL && !keyOnly
	id, _ := text("id", true)
	if !eeAppID.MatchString(id) {
		fail(`"id" must be lowercase letters, digits and dashes`)
	}
	if c, _ := text("category", true); !slices.Contains(eeCategories, c) {
		fail(`"category" is not one of %s`, strings.Join(eeCategories, ", "))
	}
	if g, ok := text("group", !settings); ok && !slices.Contains(eeGroups, g) {
		fail(`"group" is not one of %s`, strings.Join(eeGroups, ", "))
	}
	if p, ok := text("envPrefix", !settings); ok && !eeEnvPrefix.MatchString(p) {
		fail(`"envPrefix" must look like OMEGA_INTEGRATION_NAME`)
	}
	text("name", true)
	text("description", !settings)
	if u, ok := text("mcpUrl", requireURL); ok {
		if !eeSafeEndpoint(u) {
			fail(`"mcpUrl" must be an HTTPS URL`)
		} else if !eePublicHost(u) {
			fail(`"mcpUrl" must name a public host; EE would list the app as missing one`)
		}
	}
	if !keyOnly {
		errs = append(errs, checkEEOAuth(app)...)
	}
	return id, errors.Join(errs...)
}

func checkEEOAuth(app canonjson.Object) []error {
	var errs []error
	fail := func(format string, args ...any) { errs = append(errs, fmt.Errorf(format, args...)) }
	raw, _ := mustGetMember(app, "oauth")
	oauth, ok := raw.(canonjson.Object)
	if !ok {
		return []error{errors.New(`"oauth" must be an object`)}
	}
	for _, m := range oauth {
		if !slices.Contains(eeOAuthKeys, m.Key) {
			fail("oauth member %q is not one EE reads", m.Key)
		}
	}
	for _, key := range []string{"authorizeUrl", "tokenUrl"} {
		if s, ok := mustGetString(oauth, key); !ok || !eeSafeEndpoint(s) {
			fail(`"oauth.%s" must be an HTTPS URL`, key)
		}
	}
	if _, ok := mustGetString(oauth, "scopes"); !ok {
		fail(`"oauth.scopes" must be text; EE reads anything else as no scopes`)
	}
	if v, _ := mustGetMember(oauth, "pkce"); v != true && v != false {
		fail(`"oauth.pkce" must be true or false; EE reads anything but false as true`)
	}
	if s, _ := mustGetString(oauth, "tokenBody"); s != "form" && s != "json" {
		fail(`"oauth.tokenBody" must be form or json; EE reads anything else as form`)
	}
	if s, _ := mustGetString(oauth, "clientAuth"); s != "body" && s != "basic" {
		fail(`"oauth.clientAuth" must be body or basic; EE reads anything else as body`)
	}
	if v, present := mustGetMember(oauth, "extraAuthorizeParams"); present {
		params, ok := v.(canonjson.Object)
		for _, m := range params {
			if _, s := m.Value.(string); !s {
				ok = false
			}
		}
		if !ok {
			fail(`"oauth.extraAuthorizeParams" must map names to text`)
		}
	}
	return errs
}

// eeSafeEndpoint is EE's safeEndpoint without development loopback: an
// https URL with a host, no credentials and no fragment.
func eeSafeEndpoint(s string) bool {
	u, err := url.Parse(s)
	return err == nil && u.Scheme == "https" && u.Hostname() != "" && u.User == nil && u.Fragment == "" && !strings.Contains(s, "#")
}

// eePublicHost holds the host to what EE's connector store accepts at
// attach (normalizeCustomConnectorOrigin, through contactableMcpEndpoint):
// a dotted DNS name, not an IP literal, localhost or a .local, .internal
// or .localhost name.
func eePublicHost(s string) bool {
	u, err := url.Parse(s)
	if err != nil {
		return false
	}
	host := strings.ToLower(u.Hostname())
	if net.ParseIP(host) != nil || !strings.Contains(host, ".") || host == "localhost" {
		return false
	}
	for _, suffix := range []string{".local", ".internal", ".localhost"} {
		if strings.HasSuffix(host, suffix) {
			return false
		}
	}
	return true
}

// jsTrim is JavaScript's String.prototype.trim: it removes ECMAScript
// WhiteSpace and LineTerminator code points at both ends.
func jsTrim(s string) string {
	return strings.TrimFunc(s, func(r rune) bool {
		switch r {
		case '\t', '\v', '\f', ' ', 0xa0, 0xfeff, '\n', '\r', 0x2028, 0x2029:
			return true
		}
		return unicode.Is(unicode.Zs, r)
	})
}

func mustGetMember(o canonjson.Object, key string) (any, bool) { return o.Get(key) }

func mustGetString(o canonjson.Object, key string) (string, bool) {
	v, _ := o.Get(key)
	s, ok := v.(string)
	return s, ok
}

var eeHeaderName = regexp.MustCompile("^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}$")

// CheckEEAppsV2File reads data as the v2 projection: {"apps": [...]} where
// each app follows v1's rules (an app with an apiKey may have an empty
// oauth, and then its mcpUrl is required) and an apiKey holds 1 to 8 parts,
// each sent in a header or the query, with a label, a name EE can send, no
// default for a secret part and an https helpUrl. There is no 64-app cap: that
// is EE's cap on the v1 settings file, which this file is not.
func CheckEEAppsV2File(data []byte) error {
	v, err := canonjson.Parse(data)
	if err != nil {
		return fmt.Errorf("EE apps v2 file: not JSON: %w", err)
	}
	obj, _ := v.(canonjson.Object)
	raw, _ := mustGetMember(obj, "apps")
	apps, ok := raw.([]any)
	if obj == nil || !ok {
		return errors.New(`EE apps v2 file: must hold {"apps": [...]}`)
	}
	var errs []error
	seen := map[string]bool{}
	for i, raw := range apps {
		app, ok := raw.(canonjson.Object)
		if !ok {
			errs = append(errs, fmt.Errorf("EE apps v2 file app %d: must be an object", i+1))
			continue
		}
		key, hasKey := mustGetMember(app, "apiKey")
		oauth, _ := mustGetMember(app, "oauth")
		keyOnly := hasKey && oauth != nil && len(oauth.(canonjson.Object)) == 0
		// v1's rules apply to everything but apiKey; a key-only app has no
		// OAuth to check and must name its MCP URL.
		rest := canonjson.Object{}
		for _, m := range app {
			if m.Key == "apiKey" || (keyOnly && m.Key == "oauth") {
				continue
			}
			rest = append(rest, m)
		}
		id, err := checkEEAppFields(rest, keyOnly, keyOnly)
		if err != nil {
			errs = append(errs, fmt.Errorf("EE apps v2 file app %d: %w", i+1, err))
		}
		if hasKey {
			if err := checkEEAPIKey(key); err != nil {
				errs = append(errs, fmt.Errorf("EE apps v2 file app %q: %w", id, err))
			}
		} else if oauth == nil {
			errs = append(errs, fmt.Errorf("EE apps v2 file app %q: needs an oauth or an apiKey", id))
		}
		if seen[id] {
			errs = append(errs, fmt.Errorf("EE apps v2 file lists app %q twice", id))
		}
		seen[id] = true
	}
	return errors.Join(errs...)
}

func checkEEAPIKey(raw any) error {
	key, ok := raw.(canonjson.Object)
	if !ok {
		return errors.New("apiKey must be an object")
	}
	praw, _ := mustGetMember(key, "parts")
	parts, ok := praw.([]any)
	if !ok || len(parts) < 1 || len(parts) > 8 {
		return errors.New("apiKey.parts must hold 1 to 8 parts")
	}
	var errs []error
	secret := false
	for _, raw := range parts {
		part, _ := raw.(canonjson.Object)
		name, _ := mustGetString(part, "name")
		fail := func(format string, args ...any) {
			errs = append(errs, fmt.Errorf("apiKey part %s: %s", name, fmt.Sprintf(format, args...)))
		}
		if in, _ := mustGetString(part, "in"); in != "header" && in != "query" {
			fail(`"in" must be header or query`)
		}
		if !eeHeaderName.MatchString(name) {
			fail("name is not an HTTP header name or query parameter name")
		}
		isSecret, _ := mustGetMember(part, "secret")
		if isSecret == true {
			secret = true
			if _, has := mustGetMember(part, "value"); has {
				fail("a secret part must not carry a value: the key is entered by the end user")
			}
		} else if isSecret != false {
			fail(`"secret" must be true or false`)
		}
		for _, k := range []string{"label", "help", "prefix", "value"} {
			if v, has := mustGetMember(part, k); has {
				if s, ok := v.(string); !ok || (k != "prefix" && jsTrim(s) != s) {
					fail("%q must be text without spaces at either end", k)
				}
			}
		}
		if l, _ := mustGetString(part, "label"); l == "" {
			fail(`"label" is required`)
		}
		if u, has := mustGetString(part, "helpUrl"); has && !eeSafeEndpoint(u) {
			fail(`"helpUrl" must be an HTTPS URL`)
		}
	}
	if !secret {
		errs = append(errs, errors.New("apiKey needs a secret part"))
	}
	return errors.Join(errs...)
}

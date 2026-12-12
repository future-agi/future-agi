package credtemplate

import (
	"regexp"
	"slices"
	"strings"
)

// Declared is one credential part a catalog provider declares
// (connector-manifest/v1 auth.credentialParts): a secret part,
// which the push carries, or a non-secret part, whose constant Value the
// catalog carries and the push never does.
type Declared struct {
	In     In
	Name   string
	Secret bool
	Value  string // non-secret parts only
	Prefix string // header parts only
	// Scheme is "basic" for an Authorization part sent as
	// "Basic base64(<key>:<BasicPassword>)"; BasicPassword is the catalog's
	// literal password, never a secret.
	Scheme        string
	BasicPassword string
	// Customer marks a non-secret part with no value in the catalog:
	// each customer sets it (an organization ID, a workspace slug), and the
	// gateway fills it at send time from the server's part_values.
	Customer bool
	// Host, when set, makes a Customer part a host selector: its value names
	// the customer's own host (a Weaviate cluster URL, a Saleor API URL) and
	// is sent only when that host is the vendor's (CheckHostSelector).
	Host *HostRule
}

// HostRule is what a host selector's value is held to: its host is one of
// Hosts, the vendor's lower-case A-label domains (exact or a subdomain), or
// any customer-owned public HTTPS DNS hostname when SelfHosted is true; and
// it names a port only when Ports lists it.
type HostRule struct {
	Hosts      []string
	Ports      []int
	SelfHosted bool
}

// SchemeBasic is the Declared.Scheme of HTTP Basic auth with a fixed password.
const SchemeBasic = "basic"

// Catalog is where the gateway reads the parts a catalog provider declares.
// catalogparts.FromManifest adapts a connector-manifest/v1 catalog.
type Catalog interface {
	// CredentialParts returns the provider's version and declared parts;
	// ok is false when the catalog has no such provider.
	CredentialParts(app, provider string) (version string, parts []Declared, ok bool)
}

// Ref is a server's catalog_ref, <app-id>/<provider-id>@<version>.
type Ref struct {
	App, Provider, Version string
}

// refPattern is the contract's catalog_ref pattern (connector-manifest/v1
// appId, providerId and semver).
var refPattern = regexp.MustCompile(`^([a-z][a-z0-9-]{1,39})/([a-z][a-z0-9-]{1,23})@((0|[1-9][0-9]*)[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*))$`)

// ParseRef parses a catalog_ref.
func ParseRef(s string) (Ref, error) {
	m := refPattern.FindStringSubmatch(s)
	if m == nil {
		return Ref{}, refuse("catalog_ref", "is not <app-id>/<provider-id>@<major>.<minor>.<patch>")
	}
	return Ref{App: m[1], Provider: m[2], Version: m[3]}, nil
}

// ForCatalogSecret compiles the pushed secret of a server added from the
// catalog (its catalog_ref; "" is ForSecret) with the parts the provider
// declares, and refuses, never sends in part or elsewhere:
//   - no catalog loaded, a catalog_ref that does not parse, a provider the
//     catalog does not have, or a catalog_ref of another major version than
//     the provider loaded;
//   - a pushed part the provider does not declare as a secret part (a
//     constant part is never pushed), or one whose prefix differs from the
//     declared one (the push's type decides the prefix: "Bearer " in
//     Authorization, except that a key typed api_key in Authorization goes
//     after the prefix the provider declares there, as PagerDuty's
//     "Token token=": the catalog's prefix, never one from the push);
//   - a declared prefix a header cannot carry;
//   - a declared secret part the push does not carry, which would send the
//     credential in part;
//   - a declared non-secret part with no value that is not customer-set,
//     which nothing supplies.
//
// Each declared constant part is added from the catalog, by the same rules
// as a pushed one, in declared order. A provider that declares no parts
// leaves the pushed parts as they are.
func ForCatalogSecret(rawURL string, sec Secret, cat Catalog, catalogRef string) (*Template, error) {
	return ForCatalogServer(rawURL, sec, cat, catalogRef, nil)
}

// ForCatalogServer is ForCatalogSecret for a server that also holds
// part_values: the values of the customer-set parts its provider declares
// (Declared.Customer), keyed by the part's declared name. Each customer-set
// part is placed with its value, in declared order, like a constant, but the
// value is the customer's text, so it is scrubbed like a secret and never put
// in an error. It refuses, naming the part and never a value, every
// customer-set part with no value (fail closed), a value that is not 1 to 253
// printable ASCII characters without a space, a name the provider does not
// declare as a customer-set part (a secret, a constant or none at all), and
// any part_values on a server with no catalog_ref. A request has no way to
// set or change one: the values come from the org config alone.
func ForCatalogServer(rawURL string, sec Secret, cat Catalog, catalogRef string, partValues map[string]string) (*Template, error) {
	if catalogRef == "" {
		if len(partValues) > 0 {
			return nil, refuse("part_values", "are for a server added from the catalog, and this one has no catalog_ref")
		}
		return ForSecret(rawURL, sec)
	}
	pushed, err := Parts(sec)
	if err != nil {
		return nil, err
	}
	pushedNames := pushedFields(sec, len(pushed))
	if cat == nil {
		return nil, refuse("catalog_ref", "names a catalog provider, but no connector catalog is loaded, so the parts it declares cannot be applied")
	}
	ref, err := ParseRef(catalogRef)
	if err != nil {
		return nil, err
	}
	version, declared, ok := cat.CredentialParts(ref.App, ref.Provider)
	if !ok {
		return nil, refuse("catalog_ref", "names %s/%s, which the loaded connector catalog does not have", ref.App, ref.Provider)
	}
	if major(version) != major(ref.Version) {
		return nil, refuse("catalog_ref", "is version %s, and the loaded catalog has %s, another major version", ref.Version, version)
	}
	if err := checkDeclarations(declared, ref); err != nil {
		return nil, err
	}
	if err := checkPartValueNames(declared, partValues, ref); err != nil {
		return nil, err
	}
	if len(declared) == 0 {
		return compile(rawURL, pushed, pushedNames)
	}
	parts, names, err := resolve(pushed, pushedNames, declared, ref, sec.Type, partValues)
	if err != nil {
		return nil, err
	}
	return compile(rawURL, parts, names)
}

// resolve matches the pushed parts to the declared ones and adds the
// declared constants, in declared order. keyType is the pushed secret's
// type: its own part, typed api_key in Authorization, takes the prefix the
// provider declares for that part (declaredPrefix).
func resolve(pushed []Part, pushedNames []fieldNames, declared []Declared, ref Ref, keyType string, partValues map[string]string) ([]Part, []fieldNames, error) {
	matched := make([]bool, len(pushed))
	var parts []Part
	var names []fieldNames
	for _, d := range declared {
		dp := Part{In: d.In, Name: d.Name, Value: d.Value, Prefix: d.Prefix, Constant: true}
		if d.Customer {
			dp.Constant = false // the customer's text: scrubbed like a secret
		}
		if d.Scheme != "" {
			if f, reason := declareBasic(d); f != "" {
				return nil, nil, refuse("catalog_ref", "%s/%s declares the secret part %s %s, whose %s %s", ref.App, ref.Provider, d.In, d.Name, f, reason)
			}
			dp.Prefix, dp.Basic = basicPrefix, d.BasicPassword
		}
		i := indexOf(pushed, dp.key())
		switch {
		case d.Secret && i < 0:
			return nil, nil, refuse("parts", "does not carry the secret part %s %s that %s/%s declares, so the credential would be sent in part",
				d.In, d.Name, ref.App, ref.Provider)
		case d.Secret:
			p := pushed[i]
			if i == 0 && d.Scheme == SchemeBasic && keyType == "api_key" && p.In == InHeader && strings.EqualFold(p.Name, "Authorization") {
				p.Prefix, p.Basic = dp.Prefix, dp.Basic
				if f, reason := checkPart(p); f != "" {
					return nil, nil, refuse(pushedNames[i].of(f), "%s", reason)
				}
			}
			if i == 0 && declaredPrefix(p, d, keyType) {
				p.Prefix = d.Prefix
				if f, reason := checkPart(p); f != "" {
					return nil, nil, refuse("catalog_ref", "%s/%s declares the secret part %s %s, whose %s %s",
						ref.App, ref.Provider, d.In, d.Name, f, reason)
				}
			}
			if p.Prefix != dp.Prefix || p.Basic != dp.Basic {
				return nil, nil, refuse(pushedNames[i].of("name"), "is sent with the prefix %q, and %s/%s declares %q",
					p.Prefix, ref.App, ref.Provider, dp.Prefix)
			}
			matched[i] = true
			parts, names = append(parts, p), append(names, pushedNames[i])
		case i >= 0 && d.Customer:
			return nil, nil, refuse(pushedNames[i].of("name"), "is a customer-set part that %s/%s takes from part_values, which is never pushed", ref.App, ref.Provider)
		case i >= 0:
			return nil, nil, refuse(pushedNames[i].of("name"), "is a constant part that %s/%s supplies, which is never pushed", ref.App, ref.Provider)
		case d.Customer:
			v, ok := partValues[d.Name]
			if !ok {
				return nil, nil, refuse("part_values", "has no value for %s, the %s %s part that %s/%s has each customer set", d.Name, d.In, d.Name, ref.App, ref.Provider)
			}
			if !customerValue(v) {
				return nil, nil, refuse("part_values", "the value of %s is not 1 to %d printable ASCII characters without a space", d.Name, MaxCustomerValueChars)
			}
			if d.Host != nil {
				if reason := CheckHostSelectorRule(v, *d.Host); reason != "" {
					return nil, nil, refuse("part_values", "the value of %s %s", d.Name, reason)
				}
			}
			dp.Value = v
			if f, reason := checkPart(dp); f != "" {
				return nil, nil, refuse("part_values", "the customer-set part %s %s: its %s %s", d.In, d.Name, f, reason)
			}
			parts = append(parts, dp)
			names = append(names, fieldNames{fixed: "part_values"})
		case d.Value == "":
			return nil, nil, refuse("catalog_ref", "%s/%s declares the non-secret part %s %s with no value, which nothing supplies",
				ref.App, ref.Provider, d.In, d.Name)
		default:
			if f, reason := checkPart(dp); f != "" {
				return nil, nil, refuse("catalog_ref", "%s/%s declares the constant part %s %s, whose %s %s", ref.App, ref.Provider, d.In, d.Name, f, reason)
			}
			parts = append(parts, dp)
			names = append(names, fieldNames{fixed: "catalog_ref"})
		}
	}
	for i, ok := range matched {
		if !ok {
			return nil, nil, refuse(pushedNames[i].of("name"), "is a part %s/%s does not declare", ref.App, ref.Provider)
		}
	}
	return parts, names, nil
}

// MaxCustomerValueChars bounds a customer-set part's value (the url_variables
// value rule: 1 to 253 printable ASCII characters, no space).
const MaxCustomerValueChars = 253

// customerValue reports whether v is a value a customer-set part may carry:
// 1 to MaxCustomerValueChars printable ASCII characters, no space.
func customerValue(v string) bool {
	if v == "" || len(v) > MaxCustomerValueChars {
		return false
	}
	for i := 0; i < len(v); i++ {
		if v[i] < '!' || v[i] > '~' {
			return false
		}
	}
	return true
}

// checkDeclarations refuses a provider whose record declares a customer-set
// part it cannot fill: one that is a secret or carries a value or a prefix,
// or a host selector that is not customer-set or names no vendor domain
// (nothing could match, so it is not read as "any host").
func checkDeclarations(declared []Declared, ref Ref) error {
	for _, d := range declared {
		switch {
		case d.Customer && (d.Secret || d.Value != "" || d.Prefix != ""):
			return refuse("catalog_ref", "%s/%s declares the customer-set part %s %s as a secret, or with a value or a prefix", ref.App, ref.Provider, d.In, d.Name)
		case d.Host != nil && (!d.Customer || len(d.Host.Hosts) == 0):
			return refuse("catalog_ref", "%s/%s declares the host selector %s %s as other than a customer-set part, or with no vendor domain", ref.App, ref.Provider, d.In, d.Name)
		}
	}
	return nil
}

// checkPartValueNames refuses a part_values name the provider does not
// declare as a customer-set part: unknown, or a secret or constant part,
// whose value a server never sets. The error names the part, never a value.
func checkPartValueNames(declared []Declared, partValues map[string]string, ref Ref) error {
	names := make([]string, 0, len(partValues))
	for name := range partValues {
		names = append(names, name)
	}
	slices.Sort(names)
	for _, name := range names {
		if !slices.ContainsFunc(declared, func(d Declared) bool { return d.Customer && d.Name == name }) {
			if !headerNamePattern.MatchString(name) {
				name = "a name that is not a part name" // tenant-chosen text is never echoed
			}
			return refuse("part_values", "names %s, which %s/%s does not declare as a customer-set part", name, ref.App, ref.Provider)
		}
	}
	return nil
}

// declaredPrefix reports whether the pushed secret's own part p goes after
// the prefix its provider declares for it (d) instead of the one the push's
// type gives: a key typed api_key in Authorization, whose provider declares
// a prefix there. The prefix comes from the catalog alone; a push carries
// none. A bearer always goes as "Bearer ", and a key the provider declares
// in Authorization with no prefix is not sent bare.
func declaredPrefix(p Part, d Declared, keyType string) bool {
	return keyType == "api_key" && d.Prefix != "" && p.In == InHeader && strings.EqualFold(p.Name, "Authorization")
}

// declareBasic is the field and reason a declared scheme cannot be placed,
// or "": only "basic", on a secret Authorization header part, with no
// prefix of its own and a bounded printable password without ':'.
func declareBasic(d Declared) (field, reason string) {
	switch {
	case d.Scheme != SchemeBasic:
		return "scheme", "is not basic"
	case d.In != InHeader || !strings.EqualFold(d.Name, "Authorization"):
		return "scheme", "is basic on a part that is not the Authorization header"
	case !d.Secret || d.Value != "":
		return "scheme", "is basic on a part that is not a secret"
	case d.Prefix != "":
		return "prefix", "is set with scheme basic"
	case !basicPattern.MatchString(d.BasicPassword):
		return "basicPassword", "is not 1 to 16 printable characters without ':'"
	}
	return "", ""
}

func indexOf(parts []Part, key string) int {
	for i, p := range parts {
		if p.key() == key {
			return i
		}
	}
	return -1
}

func major(version string) string {
	m, _, _ := strings.Cut(version, ".")
	return m
}

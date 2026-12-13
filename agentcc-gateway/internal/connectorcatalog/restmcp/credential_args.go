package restmcp

import (
	"strconv"
	"strings"
	"unicode"
)

// A call's credential is the connection's: the runtime places it on the
// vendor request from the credential the gateway sends with the call, after
// the gateway's approval step (credential.go), and never from the call's
// arguments, so no credential is ever part of the arguments an approval
// binds. The arguments cannot carry one either: an argument the schema does
// not define is refused (buildRequest), as is a member a closed object does
// not declare (validate.go), and a member named like a credential in an
// object the schema leaves open (Shopify's GraphQL variables, say) is
// refused here, unless the tool's schema declares that name itself.

// kwReserved is the keyword of a refusal of a credential-named member.
const kwReserved = "reservedProperty"

// credentialFieldNames name a credential field. The provider's own
// credential part names are added per app (credentialSpec.names). Names are
// compared by credentialNameKey: without case or separators.
var credentialFieldNames = []string{"api_key", "access_token", "authorization", "proxy_authorization",
	"password", "headers", "cookie", "secret_key", "client_secret", "refresh_token"}

// credentialNameKey is a name without case, width or any character but a
// letter or a digit, so api_key, apiKey, API-Key, "api key", the fullwidth
// ＡＰＩ＿ＫＥＹ and paſſword (long s) are the names they spell. A
// fullwidth letter or digit is its ASCII one and a letter is folded the
// Unicode way (the long s is s, the Kelvin sign k); what is then not an
// ASCII letter or digit is dropped.
func credentialNameKey(name string) string {
	var b strings.Builder
	for _, r := range name {
		if r >= 0xFF01 && r <= 0xFF5E { // fullwidth ASCII
			r -= 0xFEE0
		}
		r = foldRune(r)
		if (r >= 'a' && r <= 'z') || (r >= '0' && r <= '9') {
			b.WriteRune(r)
		}
	}
	return b.String()
}

// foldRune is r case folded: the lower case of the least rune r is equal to
// under simple case folding, so every rune of an orbit has one key.
func foldRune(r rune) rune {
	least := r
	for f := unicode.SimpleFold(r); f != r; f = unicode.SimpleFold(f) {
		if f < least {
			least = f
		}
	}
	return unicode.ToLower(least)
}

// names is the name of every credential part and constant of the provider,
// the host selector and the raw Basic parts included.
func (s *credentialSpec) names() []string {
	var out []string
	for _, p := range append(append([]credPart(nil), s.parts...), s.consts...) {
		out = append(out, p.name)
	}
	if s.basic != nil {
		out = append(out, s.basic.userPart, s.basic.passPart)
	}
	if s.host != nil {
		out = append(out, s.host.name)
	}
	return out
}

// reserveCredentialNames sets the names a body may not use for a member its
// schema leaves open: the credential field names and parts, less any name
// the body schema declares itself.
func (s *inputSchema) reserveCredentialNames(parts []string) {
	if s.check == nil {
		return
	}
	declared := map[string]bool{}
	s.check.declaredNames(declared)
	s.declared = declared
	s.credNames = map[string]bool{}
	for _, n := range append(append([]string(nil), credentialFieldNames...), parts...) {
		key := credentialNameKey(n)
		if key == "" {
			continue
		}
		s.credNames[key] = true
	}
	for name := range declared {
		delete(s.credNames, credentialNameKey(name))
	}
}

// declaredNames adds every property name the schema declares, at any depth.
func (s *vschema) declaredNames(out map[string]bool) {
	if s == nil {
		return
	}
	for name, c := range s.props {
		out[name] = true
		c.declaredNames(out)
	}
	s.addl.declaredNames(out)
	s.items.declaredNames(out)
	s.not.declaredNames(out)
	for _, list := range [][]*vschema{s.allOf, s.anyOf, s.oneOf} {
		for _, c := range list {
			c.declaredNames(out)
		}
	}
}

// refuseCredentialNames refuses a body that holds a credential-named member
// at any depth. The refusal names the object that holds it, by a pointer
// through declared names and indices only: the member's name, and any name
// the caller made up on the way to it, are not repeated.
func (s *inputSchema) refuseCredentialNames(n *jnode, ptr string) *argError {
	if len(s.credNames) == 0 {
		return nil
	}
	type item struct {
		n      *jnode
		ptr    string
		frozen bool // the path holds a name the schema does not declare
	}
	stack := []item{{n, ptr, false}}
	for len(stack) > 0 {
		it := stack[len(stack)-1]
		stack = stack[:len(stack)-1]
		switch it.n.kind {
		case jObject:
			for i, k := range it.n.keys {
				if s.credNames[credentialNameKey(k)] {
					return schemaError(kwReserved, it.ptr)
				}
				next := item{it.n.vals[i], it.ptr, it.frozen || !s.declared[k]}
				if !next.frozen {
					next.ptr = pointerTo(it.ptr, k)
				}
				stack = append(stack, next)
			}
		case jArray:
			for i, v := range it.n.vals {
				next := item{v, it.ptr, it.frozen}
				if !it.frozen {
					next.ptr = it.ptr + "/" + strconv.Itoa(i)
				}
				stack = append(stack, next)
			}
		}
	}
	return nil
}

package manifest

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"math/big"
	"reflect"
	"slices"
	"strings"
	"unicode/utf8"
)

func checkTriggers(t *Triggers, raw map[string]any) []error {
	if t == nil {
		return nil
	}
	var errs []error
	seen := map[string]bool{}
	for i, e := range t.Events {
		at := fmt.Sprintf("/triggers/events/%d", i)
		add := func(field, message string) { errs = append(errs, fmt.Errorf("%s%s: %s", at, field, message)) }
		if seen[e.Event] {
			add("/event", "duplicate event name")
		}
		seen[e.Event] = true
		event := raw["triggers"].(map[string]any)["events"].([]any)[i].(map[string]any)
		sig := event["signature"].(map[string]any)
		if e.Signature.Scheme == "hmac-sha256" {
			for _, key := range []string{"header", "prefix", "format"} {
				if _, ok := sig[key]; !ok {
					add("/signature/"+key, "is required for hmac-sha256")
				}
			}
		} else if len(sig) != 1 {
			add("/signature", "none permits only scheme")
		}
		if e.Signature.Format == "stripe-v1" && (e.Signature.Prefix == nil || *e.Signature.Prefix != "v1=") {
			add("/signature/prefix", "stripe-v1 requires v1=")
		}
		if e.Signature.Format == "slack-v0" && (e.Signature.Prefix == nil || *e.Signature.Prefix != "v0=") {
			add("/signature/prefix", "slack-v0 requires v0=")
		}
		if e.Signature.Format == "twilio-sha1" && (e.Signature.Prefix == nil || *e.Signature.Prefix != "") {
			add("/signature/prefix", "twilio-sha1 requires an empty prefix")
		}
		if e.Signature.Format == "twilio-sha1" && e.Signature.Encoding != "base64" {
			add("/signature/encoding", "twilio-sha1 requires base64")
		}
		if e.Signature.Encoding == "base64" && e.Signature.Format != "raw" && e.Signature.Format != "twilio-sha1" {
			add("/signature/encoding", "base64 requires raw or twilio-sha1 format")
		}
		if (e.Payload.IdentitySource == "github-headers" || e.Payload.IdentitySource == "headers") && (e.Payload.EventIDPointer != "/id" || e.Payload.EventTypePointer != "/type") {
			add("/payload", "header identity requires /id and /type in the adapter view")
		}
		payload := event["payload"].(map[string]any)
		for _, key := range []string{"eventIdHeader", "eventTypeHeader"} {
			_, present := payload[key]
			if e.Payload.IdentitySource == "headers" && !present {
				add("/payload/"+key, "is required for headers identity")
			}
			if e.Payload.IdentitySource != "headers" && present {
				add("/payload/"+key, "requires headers identity")
			}
		}
		if len(e.FilterSchema) > 0 && !validTriggerFilter(e.FilterSchema) {
			add("/filterSchema", "must declare bounded scalar equality predicates on JSON pointers")
		}
		facts := []string{"event", "description", "delivery"}
		for _, parent := range []string{"signature", "payload"} {
			for _, key := range sortedNames(event[parent].(map[string]any)) {
				facts = append(facts, parent+"."+key)
			}
		}
		if len(e.FilterSchema) > 0 {
			facts = append(facts, "filterSchema")
		}
		errs = append(errs, prefixed(at, checkSources(event, e.Sources, facts))...)
	}
	return errs
}

// Filters are data-only AND predicates; no schema interpreter or remote refs.
func validTriggerFilter(data json.RawMessage) bool {
	var schema map[string]any
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber() // Enum identity must not round integers through float64.
	var trailing any
	if len(data) > 16384 || decoder.Decode(&schema) != nil || decoder.Decode(&trailing) != io.EOF {
		return false
	}
	props, ok := schema["properties"].(map[string]any)
	if !ok || len(schema) != 3 || schema["type"] != "object" || schema["additionalProperties"] != false || len(props) > 16 {
		return false
	}
	scalar := func(v any) bool {
		switch x := v.(type) {
		case nil, bool, json.Number:
			return true
		case string:
			return utf8.RuneCountInString(x) <= 256
		}
		return false
	}
	for pointer, value := range props {
		if stringDefs["triggerPointer"].validate("triggerPointer", pointer) != nil {
			return false
		}
		predicate, ok := value.(map[string]any)
		if !ok || len(predicate) < 1 || len(predicate) > 3 {
			return false
		}
		for key, value := range predicate {
			switch key {
			case "type":
				kind, ok := value.(string)
				if !ok || !slices.Contains([]string{"string", "number", "integer", "boolean", "null"}, kind) {
					return false
				}
			case "const":
				if !scalar(value) {
					return false
				}
			case "enum":
				values, ok := value.([]any)
				if !ok || len(values) < 1 || len(values) > 32 {
					return false
				}
				seen := map[string]bool{}
				for _, item := range values {
					identity := triggerEnumIdentity(item)
					if !scalar(item) || seen[identity] {
						return false
					}
					seen[identity] = true
				}
			default:
				return false
			}
		}
	}
	return true
}

// Normalize decimal digits, not a float64 or an expanded power of ten: even
// enormous exponents cost space proportional only to the input's byte length.
func triggerEnumIdentity(value any) string {
	n, ok := value.(json.Number)
	if !ok {
		raw, _ := json.Marshal(value)
		return string(raw)
	}
	digits, sign, exponent := string(n), "", new(big.Int)
	if strings.HasPrefix(digits, "-") {
		sign, digits = "-", digits[1:]
	}
	if i := strings.IndexAny(digits, "eE"); i >= 0 {
		exponent.SetString(digits[i+1:], 10)
		digits = digits[:i]
	}
	if i := strings.IndexByte(digits, '.'); i >= 0 {
		exponent.Sub(exponent, big.NewInt(int64(len(digits)-i-1)))
		digits = digits[:i] + digits[i+1:]
	}
	digits = strings.TrimLeft(digits, "0")
	if digits == "" {
		return "number:0"
	}
	trimmed := strings.TrimRight(digits, "0")
	exponent.Add(exponent, big.NewInt(int64(len(digits)-len(trimmed))))
	return "number:" + sign + trimmed + "e" + exponent.String()
}

// TriggerEvents requires vendor citations and an installed, authorized adapter.
func TriggerEvents(a *App, p *Provider, adapterAuthorized func(TriggerEvent) bool) []TriggerEvent {
	out := []TriggerEvent{}
	if a == nil || p == nil || a.ID != p.App || p.Triggers == nil || adapterAuthorized == nil {
		return out
	}
	data, err := json.Marshal(p.Triggers)
	if err != nil {
		return out
	}
	t, raw, errs := decodeRecord[Triggers]("triggers.json", data)
	if len(errs) != 0 || len(checkTriggers(t, map[string]any{"triggers": raw})) != 0 {
		return out
	}
	for _, e := range t.Events {
		if e.Signature.Scheme == "none" && e.Delivery != "poll" {
			continue
		}
		if !slices.ContainsFunc(e.Sources, func(s Source) bool { return !VendorOwned(a, s.URL) }) && adapterAuthorized(e) {
			out = append(out, e)
		}
	}
	return out
}

func diffTriggers(ch *Change, old, next *Triggers) {
	index := func(t *Triggers) map[string]TriggerEvent {
		out := map[string]TriggerEvent{}
		if t != nil {
			for _, e := range t.Events {
				e.Description, e.Sources = "", nil
				if e.Signature.Encoding == "" {
					e.Signature.Encoding = "hex"
				}
				if e.Payload.IdentitySource == "" {
					e.Payload.IdentitySource = "payload"
				}
				out[e.Event] = e
			}
		}
		return out
	}
	o, n := index(old), index(next)
	for _, name := range sortedNames(o) {
		if e, ok := n[name]; !ok || !reflect.DeepEqual(o[name], e) {
			ch.need(BumpMajor, "trigger %s removed or its delivery, identity, signature or filter contract changed", name)
		}
	}
	for _, name := range sortedNames(n) {
		if _, ok := o[name]; !ok {
			ch.need(BumpMinor, "trigger %s added", name)
		}
	}
}

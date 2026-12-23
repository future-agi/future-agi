package recognize

import (
	"regexp"
	"sync"

	"github.com/nyaruka/phonenumbers"
)

// phoneNationalPrefixPresentIfRequired is the VALID leniency's
// is_national_prefix_present_if_required, for the parity matcher.
//
// The library exports a function of that name, but it cannot fail. It asks
// whether the number's formatting rule is just the first group ("$1",
// optionally in brackets) with an unanchored MatchString, and every rule
// contains "$1", so a rule such as "0$1" counts as first-group-only and the
// prefix is never required. Java libphonenumber and python-phonenumbers match
// the whole rule. This port follows the library's code in every other step,
// through its exported accessors; the helpers below port the unexported
// helpers it calls.
func phoneNationalPrefixPresentIfRequired(number *phonenumbers.PhoneNumber) bool {
	// A number written with its country code needs no national prefix.
	if number.GetCountryCodeSource() != phonenumbers.PhoneNumber_FROM_DEFAULT_COUNTRY {
		return true
	}
	metadata := phoneMetadataForRegion(phonenumbers.GetRegionCodeForCountryCode(int(number.GetCountryCode())))
	if metadata == nil {
		return true
	}
	return phoneNationalPrefixPresent(metadata, phonenumbers.GetNationalSignificantNumber(number), number.GetRawInput())
}

// phoneNationalPrefixPresent is the part of the check that reads the region's
// metadata. It takes the metadata as an argument so that tests can supply
// formatting rules the shipped metadata may not have.
func phoneNationalPrefixPresent(metadata *phonenumbers.PhoneMetadata, nationalNumber, rawInput string) bool {
	format := phoneFormatForNumber(metadata.GetNumberFormat(), nationalNumber)
	// Only a formatting rule that writes a national prefix can require one.
	if format == nil || format.GetNationalPrefixFormattingRule() == "" {
		return true
	}
	if format.GetNationalPrefixOptionalWhenFormatting() {
		return true
	}
	if phoneFirstGroupOnly(format.GetNationalPrefixFormattingRule()) {
		return true
	}
	// The prefix is required, so it must start the digits as written. Use the
	// library's digit normalization: its parser has already accepted these
	// digits, and the stripping below must see the same ones.
	return phoneStripsNationalPrefix(phonenumbers.NormalizeDigitsOnly(rawInput), metadata)
}

// phoneFirstGroupOnlyRE is the library's FIRST_GROUP_ONLY_PREFIX_PATTERN,
// \(?\$1\)?, anchored at both ends as Java's matches() and Python's fullmatch
// apply it. This anchoring is the fix: "0$1" no longer counts.
var phoneFirstGroupOnlyRE = regexp.MustCompile(`^(?:\(?\$1\)?)$`)

// phoneFirstGroupOnly is the library's formattingRuleHasFirstGroupOnly with
// the anchored pattern.
func phoneFirstGroupOnly(rule string) bool {
	return rule == "" || phoneFirstGroupOnlyRE.MatchString(rule)
}

// phoneFormatForNumber is the library's chooseFormattingPatternForNumber: the
// first format whose pattern matches the whole national number and whose last
// (most detailed) leading-digits pattern, if it has any, matches at its start.
func phoneFormatForNumber(formats []*phonenumbers.NumberFormat, nationalNumber string) *phonenumbers.NumberFormat {
	for _, f := range formats {
		whole := `^(?:` + f.GetPattern() + `)$`
		if !phonePattern(whole).MatchString(nationalNumber) {
			continue
		}
		leading := f.GetLeadingDigitsPattern()
		if len(leading) == 0 {
			return f
		}
		start := `^(?:` + leading[len(leading)-1] + `)`
		if phonePattern(start).MatchString(nationalNumber) {
			return f
		}
	}
	return nil
}

// phoneStripsNationalPrefix reports whether the library's
// maybeStripNationalPrefixAndCarrierCode would strip a national prefix from
// the start of number, a string of ASCII digits: national_prefix_for_parsing
// must match there, and if the number as written is viable for the region's
// general pattern, so must the rest (or its national_prefix_transform_rule
// rewrite). Only the verdict is needed, so neither the stripped number nor the
// carrier code is kept.
func phoneStripsNationalPrefix(number string, metadata *phonenumbers.PhoneMetadata) bool {
	prefix := metadata.GetNationalPrefixForParsing()
	if number == "" || prefix == "" {
		return false
	}
	prefixRE := phonePattern(`^(?:` + prefix + `)`)
	m := prefixRE.FindStringSubmatchIndex(number)
	if m == nil {
		return false
	}
	nationalRE := phonePattern(`^(?:` + metadata.GetGeneralDesc().GetNationalNumberPattern() + `)$`)
	viable := nationalRE.MatchString(number)
	// As in the library, a transform applies only when the prefix pattern's
	// last group took part in the match.
	last := len(m)/2 - 1
	transform := metadata.GetNationalPrefixTransformRule()
	if transform == "" || m[2*last] < 0 {
		return !viable || nationalRE.MatchString(number[m[1]:])
	}
	// The pattern is anchored, so this rewrites only the prefix match.
	return !viable || nationalRE.MatchString(prefixRE.ReplaceAllString(number, transform))
}

// phonePatterns caches compiled metadata patterns. The library has the same
// cache but does not export it. Region passes run on concurrent requests, so
// the cache must be safe for concurrent use; it holds at most the patterns of
// the regions that reach this check.
var phonePatterns sync.Map

func phonePattern(expr string) *regexp.Regexp {
	if re, ok := phonePatterns.Load(expr); ok {
		return re.(*regexp.Regexp)
	}
	// The library compiles the same metadata patterns with MustCompile when it
	// parses, so these compile too. A panic would be recovered by the scan and
	// mask the value.
	re, _ := phonePatterns.LoadOrStore(expr, regexp.MustCompile(expr))
	return re.(*regexp.Regexp)
}

// phoneRegionMetadata indexes the library's metadata by region code, as its
// unexported getMetadataForRegion does. Entries for non-geographic calling
// codes (region "001") are left out, as there.
var phoneRegionMetadata = sync.OnceValue(func() map[string]*phonenumbers.PhoneMetadata {
	coll, err := phonenumbers.MetadataCollection()
	if err != nil {
		return nil
	}
	byRegion := make(map[string]*phonenumbers.PhoneMetadata, len(coll.GetMetadata()))
	for _, md := range coll.GetMetadata() {
		if id := md.GetId(); id != phonenumbers.REGION_CODE_FOR_NON_GEO_ENTITY {
			byRegion[id] = md
		}
	}
	return byRegion
})

func phoneMetadataForRegion(region string) *phonenumbers.PhoneMetadata {
	return phoneRegionMetadata()[region]
}

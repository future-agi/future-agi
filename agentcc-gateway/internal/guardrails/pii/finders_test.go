package pii

import (
	"math/rand/v2"
	"reflect"
	"regexp"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/startregexp/startregexptest"
)

// samples has matches of each kind, whole and in their other forms.
var samples = map[string][]string{
	"email":           {"ann.b+c@mail.example.com", "a@b.co", "x_y%z-1@a-b.org"},
	"phone":           {"+1 415-555-1234", "(415) 555-1234", "415.555.1234", "+14155551234"},
	"ssn":             {"123-45-6789", "001 23 4567", "899-12-3456"},
	"credit_card":     {"4111 1111 1111 1111", "5500-0000-0000-0004", "340000000000009", "6011000000000004", "3711 123456 12345"},
	"ipv4":            {"192.168.0.1", "255.249.199.09"},
	"ipv6":            {"2001:0db8:0:0:0:ff00:42:8329"},
	"dob":             {"date of birth: 01/02/1990", "born on 1990-12-31", "DOB #: 1-2-1990", "birth  date is 3/4/1950"},
	"passport":        {"passport: A12345678", "Passport # 123456789"},
	"drivers_license": {"driver's license: D1234567", "DL#: A12345", "drivers lic  B9999"},
	"iban":            {"DE89370400440532013000", "GB29NWBK60161331926819"},
	"zip_code":        {"94105-1234"},
	"aws_key":         {"AKIA" + "ABCDEFGH01234567"},
	"api_key":         {"sk-" + "abcdefghij0123456789", "token_" + "ABCDEFGHIJ0123456789x", "key-" + "aaaaaaaaaabbbbbbbbbb"},
	"url_credentials": {"https://user:pw@host", "http://a:b@c/d"},
	"mac_address":     {"00:1A:2b:3C:4d:5E", "AA:bb:CC:dd:EE:ff"},
	"ein":             {"12-3456789"},
	"mrn":             {"MRN-123456", "MRN 1234567890"},
	"bitcoin":         {"1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa", "3J98t1WpEZ73CNmQviecrnyiWrnqRhWNLy"},
}

// Each kind finds what its pattern finds, at the same places.
func TestFindersFindWhatTheirPatternsFind(t *testing.T) {
	borders := []string{"", "", " ", "-", ".", "_", "@", ":", "/", "+", "1", "a", "Z", "\n", "\"", "\\", "\u00e9", "\u017f", "\u212a", "\xff", "\xc3", "\xe2\x84", "\xaa"}
	for kind, pattern := range defaultPatterns() {
		t.Run(kind, func(t *testing.T) {
			t.Parallel()
			if len(samples[kind]) == 0 {
				t.Fatal("give the kind samples")
			}
			plain, find := regexp.MustCompile(pattern), finder(kind, pattern)
			found := 0
			compare := func(text string) {
				want, got := plain.FindAllStringIndex(text, -1), find(text)
				if len(want)+len(got) > 0 && !reflect.DeepEqual(got, want) {
					t.Fatalf("%q: %v, want %v", text, got, want)
				}
				found += len(want)
			}
			for _, sample := range samples[kind] {
				for _, before := range borders {
					for _, after := range borders {
						compare(before + sample + after)
						compare(sample + before + after + sample)
					}
				}
			}
			r := rand.New(rand.NewPCG(1, 1))
			pick := func(of []string) string { return of[r.IntN(len(of))] }
			for range 20_000 {
				var b strings.Builder
				for range 1 + r.IntN(5) {
					sample := pick(samples[kind])
					i := r.IntN(len(sample))
					switch r.IntN(8) {
					case 0:
						sample = sample[:i] + pick(borders) + sample[i:]
					case 1:
						sample = sample[:i] + sample[i+1:]
					case 2:
						sample = sample[i:]
					case 3:
						sample = sample[:i]
					case 4:
						sample = strings.ToUpper(sample)
					}
					b.WriteString(pick(borders) + sample + pick(borders))
				}
				compare(b.String())
			}
			if found < 10_000 {
				t.Errorf("only %d matches in all texts", found)
			}
		})
	}
}

// A text full of places where a match could start takes time in proportion to its length.
func TestATextFullOfStartsTakesTimeInProportion(t *testing.T) {
	texts := map[string][]string{
		"email":           {"@", "a@", "a@a", "a", "a.@a.", "a@a@a."},
		"phone":           {"+1 ", "(415) ", "415-555-", "+1415"},
		"ssn":             {"123-", "123-45-"},
		"credit_card":     {"4111 ", "4111-1111-", "3711 "},
		"ipv4":            {"1.", "255.255.255. "},
		"ipv6":            {"a:", "ffff:"},
		"dob":             {"born ", "born - ", "date of ", "dob is ", "dob:"},
		"passport":        {"passport", "passport ", "passport:#"},
		"drivers_license": {"DL", "DL ", "driver", "driver's license "},
		"iban":            {"DE89", "DE89 "},
		"zip_code":        {"94105-", "94105 "},
		"aws_key":         {"AKIA", "AKIA "},
		"api_key":         {"sk-", "key_", "sk-abc "},
		"url_credentials": {"http://a:", "http://", "http://a:a "},
		"mac_address":     {"00:", "aa:aa:"},
		"ein":             {"12-", "12 "},
		"mrn":             {"MRN", "MRN-", "MRN "},
		"bitcoin":         {"1", "1a", "3A "},
	}
	for kind, pattern := range defaultPatterns() {
		t.Run(kind, func(t *testing.T) {
			startregexptest.InProportion(t, texts[kind], func(text string) { finder(kind, pattern)(text) })
		})
	}
}

package recognize

import (
	"strings"
	"testing"
)

func TestCreditCard(t *testing.T) {
	runScrubCases(t, []scrubCase{
		{"cc-pos-01", "4111111111111111", "<CREDIT_CARD>"},
		{"cc-pos-02", "4111-1111-1111-1111", "<CREDIT_CARD>"},
		{"cc-pos-03", "4111 1111 1111 1111", "<CREDIT_CARD>"},
		{"cc-pos-04", "4111-1111 1111-1111", "<CREDIT_CARD>"},
		{"cc-pos-05", "5555 5555 5555 4444", "<CREDIT_CARD>"},
		{"cc-pos-06", "378282246310005", "<CREDIT_CARD>"},
		{"cc-pos-07", "4222222222222", "<CREDIT_CARD>"},
		{"cc-pos-08", "6011111111111117", "<CREDIT_CARD>"},
		{"cc-amex-grouped-01", "3782 822463 10005", "<CREDIT_CARD>"},
		{"cc-luhn-bad-01", "4111111111111112", "4111111111111112"},
		{"cc-lookahead-01", "1000000000009", "<PHONE_NUMBER>"},
		{"cc-lookahead-02", "1000 000 000 009", "<CREDIT_CARD>"},
		{"cc-lookahead-03", "1000000000000008", "<CREDIT_CARD>"},
		{"cc-prefix-01", "2221000000000009", "2221000000000009"},
		{"cc-prefix-02", "5610591081018250", "5610591081018250"},
		{"cc-sep-01", "4111  1111 1111 1111", "<PHONE_NUMBER>"},
		{"cc-boundary-01", "4111111111111111x", "4111111111111111x"},
		{"cc-trailing-01", "4111 1111 1111 1111 111", "<CREDIT_CARD><PHONE_NUMBER>"},
		{"cc-fullwidth-01", "4１１１ １１１１ １１１１ １１１１", "<CREDIT_CARD>"},
		{"cc-context-01", "account 4111111111111111", "account <CREDIT_CARD>"},
		{"cc-merge-space-01", "4111111111111111 5555555555554444", "<CREDIT_CARD>"},
		{"offset-accent-01", "Café crème: 4111 1111 1111 1111", "Café crème: <CREDIT_CARD>"},
		{"word-rune-before", "é4111111111111111", "é4111111111111111"},
	})
}

type boolCase struct {
	in   string
	want bool
}

func TestLuhnValid(t *testing.T) {
	cases := []boolCase{
		{"4111111111111111", true},
		{"4111-1111 1111-1111", true},
		{"4111111111111112", false},
		{"378282246310005", true},
		{"4" + strings.Repeat("１", 15), true},
		{"3704004405320130", false},
	}
	for _, c := range cases {
		if got := luhnValid(c.in); got != c.want {
			t.Errorf("luhnValid(%q) = %v, want %v", c.in, got, c.want)
		}
	}
}

func TestCreditCardExcluded(t *testing.T) {
	cases := []boolCase{
		{"1000000000009", true},
		{"1000000000009 x", true},
		{"10000000000090", false},
		{"1000 000 000 009", false},
		{"4000000000009", false},
		{"1" + strings.Repeat("０", 11) + "９", true},
	}
	for _, c := range cases {
		if got := creditCardExcluded(c.in, 0); got != c.want {
			t.Errorf("creditCardExcluded(%q) = %v, want %v", c.in, got, c.want)
		}
	}
}

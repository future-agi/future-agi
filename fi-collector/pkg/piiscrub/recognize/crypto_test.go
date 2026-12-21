package recognize

import "testing"

func TestCrypto(t *testing.T) {
	runScrubCases(t, []scrubCase{
		{"crypto-pos-01", "send to 1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2", "send to <CRYPTO>"},
		{"crypto-pos-02", "3J98t1WpEZ73CNmQviecrnyiWrnqRhWNLy", "<CRYPTO>"},
		{"crypto-pos-03", "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4", "<CRYPTO>"},
		{"crypto-pos-04", "bc1p5d7rjq7g6rdk2yhzks9smlaqtedr4dekq08ge8ztwac72sfr9rusxg3297", "<CRYPTO>"},
		{"crypto-upper-01", "BC1QW508D6QEJXTDG4Y5R3ZARVARY0C5XW7KV8F3T4", "BC1QW508D6QEJXTDG4Y5R3ZARVARY0C5XW7KV8F3T4"},
		{"crypto-mixedcase-01", "bc1qW508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4", "bc1qW508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4"},
		{"crypto-checksum-01", "1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN3", "1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN3"},
		{"crypto-checksum-02", "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t5", "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t5"},
		{"crypto-base58-chars-01", "10OIlabcdefghijkmnopqrstuvwxyz", "10OIlabcdefghijkmnopqrstuvwxyz"},
		{"crypto-greedy-01", "1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2abc", "1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2abc"},
		{"crypto-greedy-02", "abc1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa", "abc1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa"},
		{"crypto-prefix-01", "x1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2", "x<CRYPTO>"},
		{"crypto-prefix-02", "a31BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2", "a31BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2"},
		{"crypto-trailing-01", "pay 1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2.", "pay <CRYPTO>."},
		{"crypto-eth-01", "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed", "0x5aAeb6053F3E94C9b9A09f<PHONE_NUMBER>E7Ef1BeAed"},
		{"crypto-hex-01", "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855", "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"},
		{"crypto-length-01", "1A1zP1eP5QGefi2DMPTfTL5SLm", "1A1zP1eP5QGefi2DMPTfTL5SLm"},
		{"crypto-length-02", "bc1qpzry9x8gfqpzry9x8gfqpzry9x8gfqpzry9x8gfqpzry9x8gfqpzry9x8gf", "bc1qpzry9x8gfqpzry9x8gfqpzry9x8gfqpzry9x8gfqpzry9x8gfqpzry9x8gf"},
		{"crypto-leading-ones-01", "11BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2", "11BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2"},
		{"crypto-fold-01", "1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2K", "1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2K"},
		{"mixed-contained-02", "1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2@example.com", "<EMAIL_ADDRESS>"},
	})
}

func TestCryptoValid(t *testing.T) {
	cases := []boolCase{
		{"1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2", true},
		{"3J98t1WpEZ73CNmQviecrnyiWrnqRhWNLy", true},
		{"1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa", true},
		{"bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4", true},
		{"bc1p5d7rjq7g6rdk2yhzks9smlaqtedr4dekq08ge8ztwac72sfr9rusxg3297", true},
		{"1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN3", false},
		{"11BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2", false},
		{"1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2K", false},
		{"BC1QW508D6QEJXTDG4Y5R3ZARVARY0C5XW7KV8F3T4", false},
		{"bc1qW508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4", false},
		{"bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t5", false},
		{"2BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2", false},
	}
	for _, c := range cases {
		if got := cryptoValid(c.in); got != c.want {
			t.Errorf("cryptoValid(%q) = %v, want %v", c.in, got, c.want)
		}
	}
}

func TestDecodeBase58LeadingOnes(t *testing.T) {
	got, ok := decodeBase58("11")
	if !ok || len(got) != 2 || got[0] != 0 || got[1] != 0 {
		t.Errorf("decodeBase58(\"11\") = %v, %v; want two zero bytes", got, ok)
	}
	got, ok = decodeBase58("12")
	if !ok || len(got) != 2 || got[0] != 0 || got[1] != 1 {
		t.Errorf("decodeBase58(\"12\") = %v, %v; want [0 1]", got, ok)
	}
	if _, ok := decodeBase58("10"); ok {
		t.Errorf("decodeBase58 accepted '0'")
	}
}

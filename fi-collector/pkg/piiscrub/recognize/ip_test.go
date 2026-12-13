package recognize

import "testing"

func TestIPv4(t *testing.T) {
	runScrubCases(t, []scrubCase{
		{"ipv4-pos-01", "server 192.0.2.1 down", "server <IP_ADDRESS> down"},
		{"ipv4-pos-02", "gateway 192.168.1.10 is up", "gateway <IP_ADDRESS> is up"},
		{"ipv4-pos-03", "mask 255.255.255.250 set", "mask <IP_ADDRESS> set"},
		{"ipv4-port-01", "10.0.0.1:8080", "<IP_ADDRESS>:8080"},
		{"ipv4-nomatch-01", "256.0.2.1", "256.0.2.1"},
		{"ipv4-nomatch-02", "build 192.0.2 only", "build 192.0.2 only"},
		{"ipv4-nomatch-03", "host 192.0.2.256", "host <PHONE_NUMBER>"},
		{"ipv4-extra-octet-01", "192.0.2.1.5", "<IP_ADDRESS><PHONE_NUMBER>"},
		{"ipv4-boundary-01", "v203.0.113.4", "v203.0.113.4"},
		{"ipv4-leading-zero-01", "host 192.0.2.001", "host <PHONE_NUMBER>"},
		{"ipv4-unicode-01", "é192.0.2.1", "é192.0.2.1"},
		{"ipv4-arabic-01", "١٩٢.٠.٢.١", "١٩٢.٠.٢.١"},
		{"ipv4-context-01", "IP 198.51.100.7", "IP <IP_ADDRESS>"},
		{"ipv4-context-02", "ship to 198.51.100.7", "ship to <IP_ADDRESS>"},
		{"ipv4-context-after-01", "198.51.100.7 is my ip", "<IP_ADDRESS> is my ip"},
		{"ipv4-merge-space-01", "192.0.2.1 198.51.100.7", "<IP_ADDRESS>"},
		{"offset-cyrillic-01", "Привет! 192.0.2.7 и 900-43-2378", "Привет! <IP_ADDRESS> и <SSN>"},
	})
}

func TestIPv6(t *testing.T) {
	runScrubCases(t, []scrubCase{
		{"ipv6-full-01", "2001:0db8:85a3:0000:0000:8a2e:0370:7334", "<IP_ADDRESS>"},
		{"ipv6-compressed-01", "2001:db8::1", "<IP_ADDRESS>1"},
		{"ipv6-loopback-01", "::1", "<IP_ADDRESS>1"},
		{"ipv6-loopback-02", "addr ::1", "addr <IP_ADDRESS>1"},
		{"ipv6-dcolon-01", "use std::vector here", "use std<IP_ADDRESS>vector here"},
		{"ipv6-dcolon-02", "Foo::Bar::baz", "Foo<IP_ADDRESS>Bar<IP_ADDRESS>baz"},
		{"ipv6-dcolon-03", ":::", "<IP_ADDRESS>:"},
		{"ipv6-zone-01", "fe80::1%eth0", "<IP_ADDRESS>1%eth0"},
		{"ipv6-zone-02", "fe80:%eth0", "fe80:%eth0"},
		{"ipv6-mapped-01", "addr ::ffff:192.0.2.1 end", "addr <IP_ADDRESS>ffff:<IP_ADDRESS> end"},
		{"ipv6-mapped-02", "x::ffff:192.0.2.1", "x<IP_ADDRESS>"},
		{"ipv6-nat64-01", "64:ff9b::192.0.2.33", "<IP_ADDRESS><IP_ADDRESS>"},
		{"ipv6-upper-01", "FE80::1", "<IP_ADDRESS>1"},
		{"ipv6-eight-01", "2001:db8:3:4:5:6:7:8", "<IP_ADDRESS>"},
		{"ipv6-nomatch-01", "aa:bb:cc:dd:ee:ff", "aa:bb:cc:dd:ee:ff"},
		{"ipv6-nomatch-02", "meeting at 12:30:45", "meeting at 12:30:45"},
		{"ipv6-context-01", "ipv6 address 2001:db8::beef", "ipv6 address <IP_ADDRESS>beef"},
	})
}

func TestIPv6Spans(t *testing.T) {
	cases := []struct {
		text string
		want [][2]int
	}{
		// Alternative 9 (":" then ":ffff:192") wins before alternative 11;
		// the IPv4 overlaps it and the anonymizer merges the two.
		{"x::ffff:192.0.2.1", [][2]int{{1, 11}, {8, 17}}},
		// Only the bare "::" pattern fires after a space (score 0.1).
		{"addr ::ffff:192.0.2.1 end", [][2]int{{5, 7}, {12, 21}}},
		// Alternative 2 then the IPv4, touching.
		{"64:ff9b::192.0.2.33", [][2]int{{0, 9}, {9, 19}}},
	}
	for _, c := range cases {
		var got [][2]int
		for _, f := range sortedFindings(Analyze(c.text)) {
			if f.Entity != EntityIP {
				t.Errorf("%q: unexpected %s finding", c.text, f.Entity)
				continue
			}
			got = append(got, [2]int{f.Start, f.End})
		}
		if len(got) != len(c.want) {
			t.Errorf("%q: spans %v, want %v", c.text, got, c.want)
			continue
		}
		for i := range got {
			if got[i] != c.want[i] {
				t.Errorf("%q: spans %v, want %v", c.text, got, c.want)
				break
			}
		}
	}
}

func TestIPScores(t *testing.T) {
	for text, want := range map[string]float64{
		"::1":             ipv6ScoreI3,
		"use std::vector": ipv6ScoreI2,
		"192.0.2.1":       ipv4ScoreI1,
	} {
		f := Analyze(text)
		if len(f) != 1 || f[0].Score != want {
			t.Errorf("Analyze(%q) = %v, want one finding scored %v", text, f, want)
		}
	}
}

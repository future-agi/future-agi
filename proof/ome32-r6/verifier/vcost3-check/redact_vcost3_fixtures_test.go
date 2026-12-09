package models

import "strings"

const vcost3Seed = "HHHHHHHHHHHH"

// Exactly 16 parts are installed in both tries with only four value records.
// Splitting each joined value drops the empty ends, but all interior parts
// have the marker on both sides. Parts of length 6–7 are marker substrings.
func vcost3WideValues() []string {
	parts := []string{
		"x", "xx", "xxx", "xxxx", "xxxxx",
		"y", "yy", "yyy", "yyyy", "yyyyy",
		"xy", "yx", "xyx", redacted[:1], redacted[:6], redacted[1:],
	}
	return vcost3PackParts(parts)
}

func vcost3PackParts(parts []string) []string {
	values := []string{vcost3Seed}
	for i := 0; i < len(parts); i += 4 {
		values = append(values, redacted+strings.Join(parts[i:i+4], redacted)+redacted)
	}
	return values
}

// Fill with complete units so no truncated marker substring can leave a gap.
func vcost3Side(n int, dense bool) string {
	x, y := 398, 281
	if dense {
		x, y = 11, 9
	}
	unit := strings.Repeat("x", x) + "yxy" + strings.Repeat("y", y) +
		redacted[:6] + "xyx" + redacted[1:] + "yy" + redacted[:1]
	return strings.Repeat(unit, n/len(unit)) + strings.Repeat("x", n%len(unit))
}

// Unlike the mixed runs, this fixture can match all seven lengths from a
// single anchor: all prefixes of the right unit and suffixes of the left
// unit are installed. The separator is itself a pair of short parts.
func vcost3SevenAtOnce(n int) (string, []string) {
	prefix, suffix := redacted[:7], redacted[1:]
	parts := []string{"x", "xy"}
	for k := 1; k <= 7; k++ {
		parts = append(parts, prefix[:k], suffix[7-k:])
	}
	fill := func(unit string, size int) string {
		return strings.Repeat(unit, size/len(unit)) + strings.Repeat("x", size%len(unit))
	}
	left := (n - len(vcost3Seed)) / 2
	return fill(strings.Repeat(suffix, 11)+"xy", left) + vcost3Seed +
		fill(strings.Repeat(prefix, 13)+"xy", n-left-len(vcost3Seed)), vcost3PackParts(parts)
}

func vcost3Bidir(n int, dense bool) string {
	left := (n - len(vcost3Seed)) / 2
	return vcost3Side(left, dense) + vcost3Seed + vcost3Side(n-left-len(vcost3Seed), dense)
}

func vcost3Oscillating(n int, widths []int, seedFirst bool) (string, int) {
	var b strings.Builder
	b.Grow(n)
	b.WriteByte('~')
	want := 1
	for i := 0; ; i++ {
		left := widths[i%len(widths)]
		right := 7 + i%11
		if seedFirst {
			left, right = right, left
		}
		if b.Len()+left+len(vcost3Seed)+right+1 > n {
			break
		}
		b.WriteString(strings.Repeat("x", left))
		b.WriteString(vcost3Seed)
		b.WriteString(strings.Repeat("x", right))
		b.WriteByte('~')
		want += len(redacted) + 1
	}
	want += n - b.Len()
	b.WriteString(strings.Repeat("~", n-b.Len()))
	return b.String(), want
}

// The public entry point takes the same synthesized values from userinfo,
// then looks for their plain-text echoes in the remainder of the message.
func vcost3URLRecords(values []string) (string, int) {
	const head, tail = "https://guest:", "@example.invalid/\n"
	var b strings.Builder
	for _, value := range values {
		b.WriteString(head)
		b.WriteString(value)
		b.WriteString(tail)
	}
	return b.String(), len(values) * (len(head) + len(redacted) + len(tail))
}

// expected counts the final bytes at TIP; older revisions may have different
// redaction behavior, so the optional oracle is enabled only for TIP.
func vcostInputRound3(id string, n int) (s string, values []string, e2e bool, expected int) {
	values = vcost3WideValues()
	switch id {
	case "VC27", "VC28":
		return "~" + vcost3Bidir(n-2, id == "VC28") + "~", values, false, len(redacted) + 2
	case "VC29", "VC30":
		values = []string{vcost3Seed}
		for k := 1; k <= 5; k++ {
			part := strings.Repeat("x", k)
			values = append(values, part+redacted+part)
		}
		var widths []int
		if id == "VC29" {
			widths = []int{4094, 4095, 4096, 4097, 4098}
		} else {
			widths = []int{127*1024 - 1, 127 * 1024, 127*1024 + 1, 159*1024 - 1, 159 * 1024, 159*1024 + 1}
		}
		s, expected = vcost3Oscillating(n, widths, id == "VC29")
		return s, values, false, expected
	case "VC31", "VC32":
		long := vcostTile("wzwwzz", n*7/8)
		values = append(values, long)
		if id == "VC32" {
			long = ""
		}
		return "~" + long + vcost3Bidir(n-len(long)-2, false) + "~", values, false, len(redacted) + 2
	case "VC33":
		records, kept := vcost3URLRecords(values)
		return records + "~" + vcost3Bidir(n-len(records)-2, true) + "~", nil, true, kept + len(redacted) + 2
	case "VC34":
		long := vcostTile("wzwwzz", n/3)
		records, kept := vcost3URLRecords(append(values, long))
		return records + "~" + long + vcost3Bidir(n-len(records)-len(long)-2, false) + "~", nil, true, kept + len(redacted) + 2
	case "VC35":
		records, kept := vcost3URLRecords(values)
		const pairs = 16
		line := "https://example.invalid/?key=" + strings.Repeat("&key=", pairs-1) + "\n"
		left := n - len(records) - n/8 - 3
		return records + "~" + vcost3Bidir(n/8, true) + "~\n" + vcostLines(line, left), nil, true,
			kept + len(redacted) + 3 + left + (left/len(line))*pairs*len(redacted)
	case "VC36":
		s, values = vcost3SevenAtOnce(n - 2)
		return "~" + s + "~", values, false, len(redacted) + 2
	}
	panic("unknown round-three case")
}

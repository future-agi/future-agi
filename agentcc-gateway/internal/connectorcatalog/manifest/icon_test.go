package manifest

import (
	"strings"
	"testing"
)

const goodSVG = `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path fill="#5E6AD2" d="M1 1h22v22H1z"/></svg>`

// iconBlock is an app's icon record with the given light mark.
func iconBlock(light string) string {
	return "icon:\n  light: '" + light + "'\n  color: '#5e6ad2'\n  source:\n" +
		"    url: https://simpleicons.org/?q=linear\n    license: CC0-1.0\n    version: 16.38.1\n    fetchedAt: 2026-11-22\n"
}

func TestAnInlineMarkIsAcceptedOnAnApp(t *testing.T) {
	fsys := fixture(t)
	edit(t, fsys, "apps/linear/app.yaml", "archetype: issue-tracker\n", "archetype: issue-tracker\n"+iconBlock(goodSVG))
	app := mustLoad(t, fsys).App("linear")
	if app.Icon == nil || app.Icon.Light != goodSVG || app.Icon.Color != "#5e6ad2" || app.Icon.Source.License != "CC0-1.0" {
		t.Fatalf("icon = %+v", app.Icon)
	}
}

func TestAnIconWithAURLInsteadOfMarkupIsRefused(t *testing.T) {
	fsys := fixture(t)
	edit(t, fsys, "apps/linear/app.yaml", "archetype: issue-tracker\n", "archetype: issue-tracker\n"+iconBlock("https://cdn.example.com/linear.svg"))
	_, err := LoadDir(fsys)
	if err == nil || !strings.Contains(err.Error(), "/icon/light") {
		t.Fatalf("a URL as the mark = %v, want a refusal at /icon/light", err)
	}
}

func TestAnIconNeedsItsSource(t *testing.T) {
	fsys := fixture(t)
	edit(t, fsys, "apps/linear/app.yaml", "archetype: issue-tracker\n", "archetype: issue-tracker\nicon:\n  light: '"+goodSVG+"'\n")
	if _, err := LoadDir(fsys); err == nil || !strings.Contains(err.Error(), "/icon/source") {
		t.Fatalf("an icon without a source = %v, want a refusal at /icon/source", err)
	}
}

func TestAnIconSourceMustBeCC0AndCited(t *testing.T) {
	for name, bad := range map[string]string{
		"license":   "license: CC0-1.0\n",
		"url":       "url: https://simpleicons.org/?q=linear\n",
		"http url":  "url: http://simpleicons.org/?q=linear\n",
		"no date":   "fetchedAt: 2026-11-22\n",
		"not a day": "fetchedAt: 2026-13-45\n",
	} {
		fsys := fixture(t)
		block := iconBlock(goodSVG)
		var replacement string
		switch name {
		case "license":
			replacement = "license: MIT\n"
		case "url":
			replacement = ""
		case "http url":
			replacement = "url: http://simpleicons.org/?q=linear\n"
			bad = "url: https://simpleicons.org/?q=linear\n"
		case "no date":
			replacement = ""
		case "not a day":
			replacement = "fetchedAt: 2026-13-45\n"
			bad = "fetchedAt: 2026-11-22\n"
		}
		block = strings.Replace(block, "    "+bad, "    "+replacement, 1)
		edit(t, fsys, "apps/linear/app.yaml", "archetype: issue-tracker\n", "archetype: issue-tracker\n"+block)
		if _, err := LoadDir(fsys); err == nil {
			t.Errorf("%s: a bad icon source loaded", name)
		}
	}
}

func TestAnIconColorIsAHexTriplet(t *testing.T) {
	for _, bad := range []string{"red", "#fff", "#12345g", "5e6ad2", "#5e6ad2ff"} {
		fsys := fixture(t)
		block := strings.Replace(iconBlock(goodSVG), "#5e6ad2", bad, 1)
		edit(t, fsys, "apps/linear/app.yaml", "archetype: issue-tracker\n", "archetype: issue-tracker\n"+block)
		if _, err := LoadDir(fsys); err == nil || !strings.Contains(err.Error(), "/icon/color") {
			t.Errorf("colour %q = %v, want a refusal at /icon/color", bad, err)
		}
	}
}

func TestCheckSVGRefusals(t *testing.T) {
	good := []string{
		goodSVG,
		`<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><g fill="#000000"><circle cx="12" cy="12" r="5"/><rect x="1" y="1" width="4" height="4" rx="1"/></g></svg>`,
		`<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path d="M0 0L1 1" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" opacity="0.5" transform="translate(1 1) scale(2)"/><polygon points="0,0 4,0 4,4"/><ellipse cx="1" cy="1" rx="1" ry="2"/><line x1="0" y1="0" x2="1" y2="1"/><polyline points="0,0 1,1"/></svg>`,
	}
	for _, s := range good {
		if err := checkSVG(s); err != nil {
			t.Errorf("%s refused: %v", s, err)
		}
	}
	bad := map[string]string{
		"no viewBox":          `<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0"/></svg>`,
		"wrong root":          `<div viewBox="0 0 1 1"><path d="M0 0"/></div>`,
		"two roots":           goodSVG + goodSVG,
		"script":              `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>`,
		"style":               `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><style>a{}</style></svg>`,
		"foreignObject":       `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><foreignObject/></svg>`,
		"use":                 `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><use/></svg>`,
		"image":               `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><image/></svg>`,
		"a":                   `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><a><path d="M0 0"/></a></svg>`,
		"title":               `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><title>x</title></svg>`,
		"href":                `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path href="https://x.example/" d="M0 0"/></svg>`,
		"xlink:href":          `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"><path xlink:href="#a" d="M0 0"/></svg>`,
		"onload":              `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><path d="M0 0"/></svg>`,
		"onclick":             `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path onclick="x" d="M0 0"/></svg>`,
		"url() paint":         `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path fill="url(#a)" d="M0 0"/></svg>`,
		"url() in stroke":     `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path stroke="URL(http://x.example)" d="M0 0"/></svg>`,
		"style attribute":     `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path style="fill:red" d="M0 0"/></svg>`,
		"class":               `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path class="a" d="M0 0"/></svg>`,
		"id":                  `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path id="a" d="M0 0"/></svg>`,
		"entity":              `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path d="M0 0&amp;"/></svg>`,
		"doctype":             `<!DOCTYPE svg [<!ENTITY x "y">]><svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path d="M0 0"/></svg>`,
		"xml declaration":     `<?xml version="1.0"?><svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path d="M0 0"/></svg>`,
		"comment":             `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><!-- x --><path d="M0 0"/></svg>`,
		"cdata":               `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><![CDATA[x]]></svg>`,
		"text content":        `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg">hello<path d="M0 0"/></svg>`,
		"foreign namespace":   `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path xmlns="http://evil.example/" d="M0 0"/></svg>`,
		"wrong svg namespace": `<svg viewBox="0 0 24 24" xmlns="http://evil.example/"><path d="M0 0"/></svg>`,
		"quote in value":      `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path d="M0 0" fill="a'b"/></svg>`,
		"javascript in value": `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path d="M0 0" fill="javascript:alert(1)"/></svg>`,
		"non-ASCII":           `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path d="M0 0" fill="é"/></svg>`,
		"newline":             "<svg viewBox=\"0 0 24 24\" xmlns=\"http://www.w3.org/2000/svg\">\n<path d=\"M0 0\"/></svg>",
		"unclosed":            `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path d="M0 0"/>`,
		"trailing markup":     goodSVG + `<path d="M0 0"/>`,
		"too long":            `<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path d="` + strings.Repeat("M0 0 ", 1700) + `"/></svg>`,
		"empty":               ``,
		"not markup":          `https://cdn.example.com/a.svg`,
	}
	for name, s := range bad {
		if err := checkSVG(s); err == nil {
			t.Errorf("%s: the markup was accepted", name)
		}
	}
}

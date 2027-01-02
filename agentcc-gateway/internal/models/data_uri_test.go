package models

import "testing"

func TestDataURI(t *testing.T) {
	for uri, want := range map[string][2]string{
		"data:image/png;base64,iVBORw0KGgo=":                      {"image/png", "iVBORw0KGgo="},
		"data:image/jpeg;base64,/9j/4AAQ":                         {"image/jpeg", "/9j/4AAQ"},
		"data:image/webp;base64,UklGRl4=":                         {"image/webp", "UklGRl4="},
		"data:application/pdf;filename=generated.pdf;base64,JVBE": {"application/pdf", "JVBE"}, // jsPDF
		"data:image/svg+xml;charset=utf-8;name=a.svg;base64,PHN2": {"image/svg+xml", "PHN2"},
		"DATA:IMAGE/PNG;BASE64,iVBO":                              {"IMAGE/PNG", "iVBO"},
		"data:;base64,JVBE":                                       {"", "JVBE"},
		"data:image/gif;base64,":                                  {"image/gif", ""},
		"data:image/png;charset=utf-8,notbase64":                  {"image/png", ""},
		"data:text/plain;name=base64,hello":                       {"text/plain", ""},
		"data:text/plain;charset=utf-8,see ;base64,JVBE":          {"text/plain", ""}, // in the text, it is no mark
		"data:image/png;base64":                                   {"image/png", ""},
		"data:application/pdf;;base64,JVBE":                       {"application/pdf", ""},
		"data:application/pdf;foo;base64,JVBE":                    {"application/pdf", ""},
		"data:application/pdf;name=a.pdf;foo;base64,JVBE":         {"application/pdf", ""},
		"data:application/pdf;=a.pdf;base64,JVBE":                 {"application/pdf", ""},
		"data:application/pdf;name=a.pdf;;base64,JVBE":            {"application/pdf", ""},
		"data:image/png;base64;name=a.png,iVBO":                   {"image/png", ""},
		"data:image/png":                                          {"", ""},
		"data:image/png,iVBO":                                     {"", ""},
		"https://example.com/a;base64,iVBO":                       {"", ""},
		"data":                                                    {"", ""},
	} {
		if mediaType, data := DataURI(uri); mediaType != want[0] || data != want[1] {
			t.Errorf("DataURI(%q) = %q, %q, want %q, %q", uri, mediaType, data, want[0], want[1])
		}
	}
}

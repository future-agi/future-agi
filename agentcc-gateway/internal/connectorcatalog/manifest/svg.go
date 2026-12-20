package manifest

import (
	"encoding/xml"
	"errors"
	"fmt"
	"io"
	"regexp"
	"strings"
)

const svgNamespace = "http://www.w3.org/2000/svg"

// svgElements are the only elements a mark may use: shapes and groups.
var svgElements = map[string]bool{
	"svg": true, "g": true, "path": true, "circle": true, "rect": true,
	"ellipse": true, "line": true, "polyline": true, "polygon": true,
}

// svgAttributes are the presentational attributes a mark may carry. Anything
// else (style, class, id, href, event handlers) is refused by name.
var svgAttributes = map[string]bool{
	"d": true, "fill": true, "fill-rule": true, "clip-rule": true, "opacity": true,
	"fill-opacity": true, "transform": true, "cx": true, "cy": true, "r": true,
	"rx": true, "ry": true, "x": true, "y": true, "x1": true, "y1": true,
	"x2": true, "y2": true, "width": true, "height": true, "points": true,
	"viewBox": true, "stroke": true, "stroke-width": true, "stroke-linecap": true,
	"stroke-linejoin": true, "stroke-miterlimit": true, "stroke-opacity": true,
	"stroke-dasharray": true, "stroke-dashoffset": true,
}

// svgValue is what an attribute value may be made of: letters, digits, space,
// and . , # ( ) % + -. No quote, colon, semicolon, slash, angle bracket or
// ampersand, so a value cannot name a URL, a scheme or a style.
var svgValue = regexp.MustCompile(`^[A-Za-z0-9 .,#()%+-]*$`)

// checkSVG refuses any markup that is not a plain mark: one <svg> root with a
// viewBox and the SVG namespace, only the elements and attributes above, no
// text, comment, processing instruction, DOCTYPE, entity or CDATA, no url()
// anywhere, ASCII on one line, at most 8 KB (the def's length cap).
func checkSVG(s string) error {
	switch {
	case s == "":
		return errors.New("is empty")
	case len(s) > 8192:
		return errors.New("is longer than 8192 characters")
	case !strings.HasPrefix(s, "<svg ") || !strings.HasSuffix(s, "</svg>"):
		return errors.New("is not one <svg> element")
	case strings.ContainsAny(s, "&\n\r\x00") || strings.Contains(s, "<!") || strings.Contains(s, "<?"):
		return errors.New("has an entity, comment, DOCTYPE, CDATA, declaration or line break")
	}
	for _, r := range s {
		if r > 0x7e || (r < 0x20 && r != '\t') {
			return errors.New("is not printable ASCII")
		}
	}
	if strings.Contains(strings.ToLower(s), "url(") || strings.Contains(strings.ToLower(s), "javascript") {
		return errors.New("names a URL or a script")
	}
	dec := xml.NewDecoder(strings.NewReader(s))
	dec.Strict = true
	depth, roots := 0, 0
	for {
		tok, err := dec.Token()
		if err == io.EOF {
			break
		}
		if err != nil {
			return fmt.Errorf("is not well-formed markup: %v", err)
		}
		switch t := tok.(type) {
		case xml.StartElement:
			if depth == 0 {
				roots++
				if roots > 1 {
					return errors.New("has more than one root element")
				}
			}
			depth++
			name := t.Name.Local
			if t.Name.Space != svgNamespace || !svgElements[name] {
				return fmt.Errorf("uses the element <%s>", name)
			}
			if (name == "svg") != (depth == 1) {
				return errors.New("has <svg> anywhere but the root")
			}
			hasViewBox, hasNS := false, false
			for _, a := range t.Attr {
				switch {
				case a.Name.Space == "" && a.Name.Local == "xmlns":
					if name != "svg" || a.Value != svgNamespace {
						return errors.New("declares a namespace other than SVG's on the root")
					}
					hasNS = true
				case a.Name.Space != "" || !svgAttributes[a.Name.Local]:
					return fmt.Errorf("uses the attribute %q", a.Name.Local)
				case !svgValue.MatchString(a.Value):
					return fmt.Errorf("has an unsafe value for %q", a.Name.Local)
				case a.Name.Local == "viewBox":
					hasViewBox = true
				}
			}
			if name == "svg" && (!hasViewBox || !hasNS) {
				return errors.New("needs a viewBox and the SVG xmlns on its root")
			}
		case xml.EndElement:
			depth--
		case xml.CharData:
			if strings.TrimSpace(string(t)) != "" {
				return errors.New("has text content")
			}
		default:
			return errors.New("has a comment, directive or processing instruction")
		}
	}
	if depth != 0 || roots != 1 {
		return errors.New("is not one closed <svg> element")
	}
	return nil
}

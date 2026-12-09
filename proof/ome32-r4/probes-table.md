| Probe file | Cases | BASE LEAK | 74e1a91a5 LEAK | tip LEAK | new (tip LEAK, BASE OK) | OK at 74e1a91a5 -> LEAK at tip | missing |
|---|--:|--:|--:|--:|---|---|---|
| `models__lens_depth_probe_test.go` | 136 | 80 | 25 | 25 | none | none | none |
| `models__lens_verify_probe_test.go` | 56 | 41 | 27 | 27 | none | none | none |
| `privacy__lens_depth_probe_test.go` | 13 | 13 | 12 | 12 | none | none | none |
| `server__lens_stream_probe_test.go` | 3 | 2 | 2 | 2 | none | none | none |
| **total** | 208 | 136 | 66 | 66 | | | |

#### `models__lens_depth_probe_test.go`

| Case id | BASE | 74e1a91a5 | tip |
|---|---|---|---|
| `TestLens_depth_Boundary/lit3-key` | OK | OK | OK |
| `TestLens_depth_Boundary/lit4-key` | LEAK | OK | OK |
| `TestLens_depth_Boundary/lit4-wordname` | LEAK | OK | OK |
| `TestLens_depth_Boundary/lit5-key` | LEAK | OK | OK |
| `TestLens_depth_Boundary/lit5-userinfo` | LEAK | OK | OK |
| `TestLens_depth_Boundary/lower-hex-1` | OK | OK | OK |
| `TestLens_depth_Boundary/lower-hex-2` | OK | OK | OK |
| `TestLens_depth_Boundary/lower-hex-3` | OK | OK | OK |
| `TestLens_depth_Boundary/lower-hex-4` | OK | OK | OK |
| `TestLens_depth_Boundary/lower-hex-5` | OK | OK | OK |
| `TestLens_depth_Boundary/lower-hex-6` | OK | OK | OK |
| `TestLens_depth_Boundary/pe-key-1` | OK | OK | OK |
| `TestLens_depth_Boundary/pe-key-2` | OK | OK | OK |
| `TestLens_depth_Boundary/pe-key-3` | OK | OK | OK |
| `TestLens_depth_Boundary/pe-key-4` | LEAK | OK | OK |
| `TestLens_depth_Boundary/pe-key-5` | LEAK | OK | OK |
| `TestLens_depth_Boundary/pe-key-6` | LEAK | OK | OK |
| `TestLens_depth_Boundary/pe-userinfo-1` | OK | OK | OK |
| `TestLens_depth_Boundary/pe-userinfo-2` | OK | OK | OK |
| `TestLens_depth_Boundary/pe-userinfo-3` | OK | OK | OK |
| `TestLens_depth_Boundary/pe-userinfo-4` | LEAK | OK | OK |
| `TestLens_depth_Boundary/pe-userinfo-5` | LEAK | OK | OK |
| `TestLens_depth_Boundary/pe-userinfo-6` | LEAK | OK | OK |
| `TestLens_depth_Boundary/qe-key-1` | OK | OK | OK |
| `TestLens_depth_Boundary/qe-key-2` | OK | OK | OK |
| `TestLens_depth_Boundary/qe-key-3` | OK | OK | OK |
| `TestLens_depth_Boundary/qe-key-4` | LEAK | OK | OK |
| `TestLens_depth_Boundary/qe-key-5` | LEAK | OK | OK |
| `TestLens_depth_Boundary/qe-key-6` | LEAK | OK | OK |
| `TestLens_depth_Boundary/qe-token-frag-1` | OK | OK | OK |
| `TestLens_depth_Boundary/qe-token-frag-2` | OK | OK | OK |
| `TestLens_depth_Boundary/qe-token-frag-3` | OK | OK | OK |
| `TestLens_depth_Boundary/qe-token-frag-4` | LEAK | OK | OK |
| `TestLens_depth_Boundary/qe-token-frag-5` | LEAK | OK | OK |
| `TestLens_depth_Boundary/qe-token-frag-6` | LEAK | OK | OK |
| `TestLens_depth_Boundary/qe-userinfo-1` | OK | OK | OK |
| `TestLens_depth_Boundary/qe-userinfo-2` | OK | OK | OK |
| `TestLens_depth_Boundary/qe-userinfo-3` | OK | OK | OK |
| `TestLens_depth_Boundary/qe-userinfo-4` | LEAK | OK | OK |
| `TestLens_depth_Boundary/qe-userinfo-5` | LEAK | OK | OK |
| `TestLens_depth_Boundary/qe-userinfo-6` | LEAK | OK | OK |
| `TestLens_depth_Controls/enc-token-pair-readable` | LEAK | LEAK | LEAK |
| `TestLens_depth_Controls/encoded-then-literal-depth2` | LEAK | OK | OK |
| `TestLens_depth_Controls/literal-q-then-encoded-2` | OK | OK | OK |
| `TestLens_depth_Controls/redirect-amp-eq-escaped-msg` | LEAK | LEAK | LEAK |
| `TestLens_depth_Controls/schemerel-query-enc1` | LEAK | LEAK | LEAK |
| `TestLens_depth_Controls/schemerel-query-key` | LEAK | LEAK | LEAK |
| `TestLens_depth_JSONEscaped/double-json` | OK | OK | OK |
| `TestLens_depth_JSONEscaped/json-amp` | OK | OK | OK |
| `TestLens_depth_JSONEscaped/json-amp-in-encoded-layer` | LEAK | LEAK | LEAK |
| `TestLens_depth_JSONEscaped/json-in-encoded-layer` | LEAK | LEAK | LEAK |
| `TestLens_depth_JSONEscaped/json-past-bound-lit` | LEAK | OK | OK |
| `TestLens_depth_JSONEscaped/json-top` | OK | OK | OK |
| `TestLens_depth_JSONEscaped/json-u002f-in-encoded` | LEAK | LEAK | LEAK |
| `TestLens_depth_MixedLayers/double-25-only` | OK | OK | OK |
| `TestLens_depth_MixedLayers/enc(literal-then-encoded)` | LEAK | LEAK | LEAK |
| `TestLens_depth_MixedLayers/literal-q-then-encoded` | OK | OK | OK |
| `TestLens_depth_MixedLayers/literal-then-encoded-auth` | LEAK | LEAK | LEAK |
| `TestLens_depth_MixedLayers/literal-then-encoded-key` | LEAK | LEAK | LEAK |
| `TestLens_depth_MixedLayers/literal-then-encoded-path` | LEAK | LEAK | LEAK |
| `TestLens_depth_MixedLayers/only-amp-escaped` | LEAK | LEAK | LEAK |
| `TestLens_depth_MixedLayers/only-at-escaped` | OK | OK | OK |
| `TestLens_depth_MixedLayers/only-colon-at-escaped` | OK | OK | OK |
| `TestLens_depth_MixedLayers/only-eq-escaped` | LEAK | LEAK | LEAK |
| `TestLens_depth_MixedLayers/only-qmark-escaped` | LEAK | LEAK | LEAK |
| `TestLens_depth_MixedLayers/pct20-space-layer` | OK | OK | OK |
| `TestLens_depth_MixedLayers/pe-qe-pe-qe` | LEAK | OK | OK |
| `TestLens_depth_MixedLayers/plus-space-layer` | OK | OK | OK |
| `TestLens_depth_MixedLayers/qe-lower-qe` | OK | OK | OK |
| `TestLens_depth_MixedLayers/qe-pe-qe` | OK | OK | OK |
| `TestLens_depth_Multi/comma-sep` | LEAK | OK | OK |
| `TestLens_depth_Multi/cut` | LEAK | OK | OK |
| `TestLens_depth_Multi/cut-text` | OK | OK | OK |
| `TestLens_depth_Multi/end-of-string-punct` | LEAK | OK | OK |
| `TestLens_depth_Multi/scheme-relative-top-deep` | LEAK | LEAK | LEAK |
| `TestLens_depth_Multi/two-urls` | LEAK | OK | OK |
| `TestLens_depth_Placement/badesc-plus-scheme-relative` | LEAK | LEAK | LEAK |
| `TestLens_depth_Placement/frag-bare-enc` | LEAK | LEAK | LEAK |
| `TestLens_depth_Placement/frag-bare-url` | LEAK | LEAK | LEAK |
| `TestLens_depth_Placement/frag-param-enc4` | LEAK | OK | OK |
| `TestLens_depth_Placement/frag-route-enc3` | OK | OK | OK |
| `TestLens_depth_Placement/path-enc` | LEAK | LEAK | LEAK |
| `TestLens_depth_Placement/path-enc-key` | LEAK | LEAK | LEAK |
| `TestLens_depth_Placement/path-literal` | LEAK | LEAK | LEAK |
| `TestLens_depth_Placement/path-literal-key` | OK | OK | OK |
| `TestLens_depth_Placement/plus-scheme-relative` | LEAK | LEAK | LEAK |
| `TestLens_depth_Placement/query-nested-path-literal` | LEAK | LEAK | LEAK |
| `TestLens_depth_Placement/userinfo-holds-url-enc` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%-at-0-cred` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%-at-0-key` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%-at-1-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%-at-1-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%-at-2-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%-at-2-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%-at-3-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%-at-3-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%-at-4-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%-at-4-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%-end-0-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%-end-1-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%-end-2-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%-end-3-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%-end-4-lit` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-at-0-cred` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-at-0-key` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-at-1-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-at-1-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-at-2-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-at-2-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-at-3-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-at-3-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-at-4-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-at-4-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-end-0-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-end-1-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-end-2-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-end-3-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%4-end-4-lit` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-at-0-cred` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-at-0-key` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-at-1-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-at-1-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-at-2-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-at-2-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-at-3-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-at-3-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-at-4-cred` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-at-4-key` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-end-0-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-end-1-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-end-2-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-end-3-lit` | OK | OK | OK |
| `TestLens_depth_Unreadable/bad%zz-end-4-lit` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad-json-escaped-url` | LEAK | LEAK | LEAK |
| `TestLens_depth_Unreadable/bad-literal-colon-at-pathescaped` | LEAK | OK | OK |
| `TestLens_depth_Unreadable/bad-then-token-pair` | LEAK | LEAK | LEAK |

#### `models__lens_verify_probe_test.go`

| Case id | BASE | 74e1a91a5 | tip |
|---|---|---|---|
| `CUTSCAN-1` | OK | OK | OK |
| `CUTSCAN-2` | OK | OK | OK |
| `CUTSCAN-3` | LEAK | OK | OK |
| `CUTSCAN-4` | OK | OK | OK |
| `F01-cut-token` | LEAK | OK | OK |
| `F02-cut-eq` | LEAK | OK | OK |
| `F03-cut-backtick` | LEAK | LEAK | LEAK |
| `F04-cut-pipe` | LEAK | LEAK | LEAK |
| `F05-cut-json` | LEAK | LEAK | LEAK |
| `F06-cut-query-schemerel` | OK | OK | OK |
| `F07-cut-after-space` | LEAK | OK | OK |
| `F08-cut-plus` | OK | OK | OK |
| `F09-cut-semicolon` | LEAK | LEAK | LEAK |
| `F13-badesc-schemerel` | OK | OK | OK |
| `F13b-x-schemerel` | LEAK | LEAK | LEAK |
| `F14-badesc-literal` | OK | OK | OK |
| `F15-badesc-depth1-key` | OK | OK | OK |
| `F16-badesc-keypair` | OK | OK | OK |
| `T01-path-terminator` | LEAK | LEAK | LEAK |
| `T02-space-after-term` | LEAK | LEAK | LEAK |
| `T03-authority-term` | LEAK | LEAK | LEAK |
| `T05-upper` | LEAK | OK | OK |
| `T06-escaped-name` | LEAK | OK | OK |
| `T07-html-amp` | LEAK | OK | OK |
| `T08-frag` | LEAK | OK | OK |
| `T09-json-eq` | LEAK | OK | OK |
| `T10-multi-term` | LEAK | OK | OK |
| `T12-two-pairs` | LEAK | OK | OK |
| `T13-schemerel-after-term` | OK | OK | OK |
| `T15-semicolon-sep` | LEAK | OK | OK |
| `T16-pipe` | OK | OK | OK |
| `T17-backtick` | OK | OK | OK |
| `T18-nested-term` | OK | OK | OK |
| `T19-tab-space` | OK | OK | OK |
| `T20-encoded-amp` | LEAK | OK | OK |
| `T21-schemerel-url-term` | LEAK | LEAK | LEAK |
| `T22-cr` | LEAK | LEAK | LEAK |
| `T23-name-x-api-key` | LEAK | OK | OK |
| `V-D1` | LEAK | LEAK | LEAK |
| `V-D2` | LEAK | LEAK | LEAK |
| `V-D3` | LEAK | LEAK | LEAK |
| `V-D4` | LEAK | LEAK | LEAK |
| `V-D5` | LEAK | LEAK | LEAK |
| `V-D6a` | LEAK | LEAK | LEAK |
| `V-D6b` | LEAK | LEAK | LEAK |
| `V-P1` | LEAK | LEAK | LEAK |
| `V-P1b` | LEAK | LEAK | LEAK |
| `V-P2` | LEAK | LEAK | LEAK |
| `V-P4` | LEAK | LEAK | LEAK |
| `V-P5a` | LEAK | LEAK | LEAK |
| `V-P5b` | LEAK | LEAK | LEAK |
| `V-P6` | LEAK | LEAK | LEAK |
| `V-P7a` | LEAK | LEAK | LEAK |
| `V-P7b` | LEAK | LEAK | LEAK |
| `V-P7c` | LEAK | LEAK | LEAK |
| `V-P8` | OK | OK | OK |

#### `privacy__lens_depth_probe_test.go`

| Case id | BASE | 74e1a91a5 | tip |
|---|---|---|---|
| `TestLens_depth_PrivacyPath/depth4-control` | LEAK | OK | OK |
| `TestLens_depth_PrivacyPath/frag-bare-url` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/json-in-encoded-layer` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/literal-then-encoded` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/literal-then-encoded-key` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/only-amp-escaped` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/only-qmark-escaped` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/path-enc` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/path-literal` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/plus-scheme-relative` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/query-nested-path-literal` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/redirect-amp-eq-escaped-msg` | LEAK | LEAK | LEAK |
| `TestLens_depth_PrivacyPath/schemerel-query-enc1` | LEAK | LEAK | LEAK |

#### `server__lens_stream_probe_test.go`

| Case id | BASE | 74e1a91a5 | tip |
|---|---|---|---|
| `assistants` | LEAK | LEAK | LEAK |
| `responses` | LEAK | LEAK | LEAK |
| `upstream-responses` | OK | OK | OK |

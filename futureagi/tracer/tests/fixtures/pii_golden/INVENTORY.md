# Presidio 2.2.362 recognizer inventory for the Go port of the scrubber

This document lists the recognizers, regexes, validators and engine rules used by
`futureagi/tracer/utils/pii_scrubber.py` for the golden corpus. The Go collector
checks its port against the same fixtures. Differences are recorded in
`fi-collector/pkg/piiscrub/DIVERGENCES.md`.

## Provenance

- **Presidio source:** the GitHub tag tarball for `2.2.362`, with sha256
  `4a23cecc4f153cbe37ebcf9b9c80c01f6473f405fc825ef3e03fe4044c9b88f9` as recorded
  for the 2.2.362 tag source. Presidio line numbers refer to that source;
  scrubber and collector line numbers refer to this repository.
  - Presidio paths are relative to the tag root, for example
    `presidio-analyzer/presidio_analyzer/pattern_recognizer.py`.
  - When a section says "lines in `X`", the bare line numbers in that section refer to `X`.
- **Lock pins:**
  - presidio-analyzer 2.2.362
  - presidio-anonymizer 2.2.362
  - spacy 3.8.13
  - en_core_web_sm 3.8.0
  - phonenumbers 9.0.26
  - regex 2026.1.15
  - tldextract 5.3.1
- **Python version:** not part of the pins (see section 9).
- **Outside the 2.2.362 tag source:** the behaviour of spaCy, the `regex` module,
  phonenumbers, tldextract, pydantic, the Python stdlib and Go is not in the 2.2.362 tag source.
  **[outside tree]** marks assumptions about those dependencies. The fixtures
  and Go tests check specific cases, not every library behaviour.

### File index

Bare Presidio file names used below map to these paths at tag 2.2.362. Every
Presidio cite in the body is one of these files.

| Name used below | Full path |
|---|---|
| `analyzer_engine.py` | `presidio-analyzer/presidio_analyzer/analyzer_engine.py` |
| `pattern_recognizer.py` | `presidio-analyzer/presidio_analyzer/pattern_recognizer.py` |
| `pattern.py` | `presidio-analyzer/presidio_analyzer/pattern.py` |
| `entity_recognizer.py` | `presidio-analyzer/presidio_analyzer/entity_recognizer.py` |
| `recognizer_result.py` (analyzer) | `presidio-analyzer/presidio_analyzer/recognizer_result.py` |
| `default_recognizers.yaml` | `presidio-analyzer/presidio_analyzer/conf/default_recognizers.yaml` |
| `recognizers_loader_utils.py` | `presidio-analyzer/presidio_analyzer/recognizer_registry/recognizers_loader_utils.py` |
| `recognizer_registry.py` | `presidio-analyzer/presidio_analyzer/recognizer_registry/recognizer_registry.py` |
| `recognizer_registry_provider.py` | `presidio-analyzer/presidio_analyzer/recognizer_registry/recognizer_registry_provider.py` |
| `schemas.py` | `presidio-analyzer/presidio_analyzer/input_validation/schemas.py` |
| `yaml_recognizer_models.py` | `presidio-analyzer/presidio_analyzer/input_validation/yaml_recognizer_models.py` |
| `nlp_engine_provider.py` | `presidio-analyzer/presidio_analyzer/nlp_engine/nlp_engine_provider.py` |
| `spacy_nlp_engine.py` | `presidio-analyzer/presidio_analyzer/nlp_engine/spacy_nlp_engine.py` |
| `ner_model_configuration.py` | `presidio-analyzer/presidio_analyzer/nlp_engine/ner_model_configuration.py` |
| `nlp_artifacts.py` | `presidio-analyzer/presidio_analyzer/nlp_engine/nlp_artifacts.py` |
| `lemma_context_aware_enhancer.py` | `presidio-analyzer/presidio_analyzer/context_aware_enhancers/lemma_context_aware_enhancer.py` |
| `context_aware_enhancer.py` | `presidio-analyzer/presidio_analyzer/context_aware_enhancers/context_aware_enhancer.py` |
| `spacy_recognizer.py` | `presidio-analyzer/presidio_analyzer/predefined_recognizers/nlp_engine_recognizers/spacy_recognizer.py` |
| `email_recognizer.py`, `ip_recognizer.py`, `credit_card_recognizer.py`, `crypto_recognizer.py`, `iban_recognizer.py`, `iban_patterns.py`, `phone_recognizer.py`, `date_recognizer.py`, `mac_recognizer.py`, `url_recognizer.py` | `presidio-analyzer/presidio_analyzer/predefined_recognizers/generic/<name>` |
| `us_ssn_recognizer.py`, `us_bank_recognizer.py`, `us_driver_license_recognizer.py`, `us_itin_recognizer.py`, `us_passport_recognizer.py`, `medical_license_recognizer.py` | `presidio-analyzer/presidio_analyzer/predefined_recognizers/country_specific/us/<name>` |
| `uk_nhs_recognizer.py` | `presidio-analyzer/presidio_analyzer/predefined_recognizers/country_specific/uk/uk_nhs_recognizer.py` |
| `anonymizer_engine.py` | `presidio-anonymizer/presidio_anonymizer/anonymizer_engine.py` |
| `recognizer_result.py` (anonymizer) | `presidio-anonymizer/presidio_anonymizer/entities/engine/recognizer_result.py` |
| `engine_base.py` | `presidio-anonymizer/presidio_anonymizer/core/engine_base.py` |
| `text_replace_builder.py` | `presidio-anonymizer/presidio_anonymizer/core/text_replace_builder.py` |
| `replace.py` | `presidio-anonymizer/presidio_anonymizer/operators/replace.py` |

In sections 3 and 4, `recognizer_result.py` means the analyzer file. In section 5.4
it means the anonymizer file unless the full path says otherwise.

---

## 1. How the scrubber calls Presidio

All lines are in `futureagi/tracer/utils/pii_scrubber.py`.

- **NLP engine:** spaCy, built through `NlpEngineProvider` with
  `{"nlp_engine_name": "spacy", "models": [{"lang_code": "en", "model_name": "en_core_web_sm"}]}`
  (`:92-96`). There is no `ner_model_configuration`, so the engine uses the default
  `NerModelConfiguration()`. See
  `presidio-analyzer/presidio_analyzer/nlp_engine/nlp_engine_provider.py:100-108`
  and `presidio-analyzer/presidio_analyzer/nlp_engine/spacy_nlp_engine.py:48-50`.
- **Analyzer:** `AnalyzerEngine(nlp_engine=nlp_engine)` with no registry (`:97`).
- **Custom recognizer:** the `API_KEY` recognizer is added with
  `analyzer.registry.add_recognizer(...)` (`:78-88`, `:98`).
- **Anonymizer:** `AnonymizerEngine()` (`:99`).
- **Analyze call:** `analyzer.analyze(text=text, language="en", entities=list(_ENTITY_OPERATORS.keys()))`
  (`:302-308`). The 8 entities are `EMAIL_ADDRESS, PHONE_NUMBER, CREDIT_CARD, US_SSN,
  IP_ADDRESS, IBAN_CODE, CRYPTO, API_KEY` (`:124-133`). The call passes no
  `score_threshold`, `context` or `allow_list`.
- **Anonymize call:** `_anonymizer.anonymize(text=text, analyzer_results=results,
  operators=_get_operator_config())` (`:311-316`). It uses the default conflict
  strategy.
  - Every entity uses `replace`, with `new_value` taken from `_TOKEN_NAMES`
    (`:136-157`).
  - **`US_SSN` becomes `<SSN>`** (`:140`). Every other entity becomes `<ENTITY_TYPE>`.
- **Empty result:** when the analyzer returns no results, the original text is
  returned unchanged (`:309-310`).

---

## 2. Registry build and effective configuration

### 2.1 Construction path

1. **No registry is passed.** `AnalyzerEngine` therefore builds one through
   `RecognizerRegistryProvider(registry_configuration={"supported_languages": ["en"]})`,
   then calls `registry.add_nlp_recognizer(nlp_engine)`
   (`presidio-analyzer/presidio_analyzer/analyzer_engine.py:60-61`, `:78-84`).
   - The provider is created without an `nlp_engine`, so its NLP-recognizer
     reconciliation returns early
     (`presidio-analyzer/presidio_analyzer/recognizer_registry/recognizer_registry_provider.py:117-120`).
   - The registry is non-empty, so `load_predefined_recognizers` is skipped
     (`analyzer_engine.py:96-99`).
2. **The default YAML is loaded.** The configuration has neither `recognizers` nor
   `global_regex_flags`, so `use_defaults` stays True. The default
   `conf/default_recognizers.yaml` is loaded and merged into the missing keys.
   See `presidio-analyzer/presidio_analyzer/recognizer_registry/recognizers_loader_utils.py`
   (`:474-484`, `:505-507`, `:538-540`, `:443-449`; path at `:544-549`).
3. **The merged config is validated and replaced** (the pydantic union and
   `model_dump` behaviour below is **[outside tree]**). It goes through
   `ConfigurationValidator.validate_recognizer_registry_configuration`, and the
   result **replaces** it (`recognizer_registry_provider.py:60-64`). The validator
   returns `RecognizerRegistryConfig(**config).model_dump(exclude_unset=False)`
   (`presidio-analyzer/presidio_analyzer/input_validation/schemas.py:76-86`).
   - `parse_recognizers` builds every `type: predefined` dict as
     `PredefinedRecognizerConfig` (`input_validation/yaml_recognizer_models.py:340-415`).
   - So each entry is dumped with all base fields: `name`, `class_name=None`,
     `enabled=True`, `type`, `supported_language=None`, `supported_languages`,
     `context=None`, `supported_entity=None` and `supported_entities=None`
     (`yaml_recognizer_models.py:54-83`).
   - The per-language `{language, context}` entries survive as dicts
     (`LanguageContextConfig`, `:14-24`).
   - `global_regex_flags` keeps the YAML value 26. The field default is also 26
     (`:279`).
4. **`RecognizerListLoader.get` builds the recognizers**
   (`recognizers_loader_utils.py:345-407`):
   - It instantiates every enabled predefined entry once per language
     (`:361-381`, language expansion at `:92-132`).
   - It passes only `name`, `supported_language` and `context`. `None`
     entity fields are popped (`:263-343`).
   - **It overwrites `global_regex_flags` on every `PatternRecognizer` with the
     config value 26** (`:395-397`).
   - It drops instances whose language is not `en` (`:399-405`, `:162-177`). That
     removes the CreditCard es/it/pl copies and every Es/It/Pl recognizer.
5. **The scrubber appends `api_key_recognizer`**
   (`futureagi/tracer/utils/pii_scrubber.py:98`;
   `presidio-analyzer/presidio_analyzer/recognizer_registry/recognizer_registry.py:201-210`).

### 2.2 Enabled `en` recognizers, and which ones run for our call

Each YAML location below is a line range in
`presidio-analyzer/presidio_analyzer/conf/default_recognizers.yaml`.

| Recognizer | YAML location | Entity (file:line) | Runs for our call |
|---|---|---|---|
| CreditCardRecognizer | 17-25 | CREDIT_CARD (`credit_card_recognizer.py:46`) | yes |
| UsBankRecognizer | 27-30 | US_BANK_NUMBER (`us_bank_recognizer.py:41`) | no |
| UsLicenseRecognizer | 32-35 | US_DRIVER_LICENSE (`us_driver_license_recognizer.py:57`) | no |
| UsItinRecognizer | 37-40 | US_ITIN (`us_itin_recognizer.py:41`) | no |
| UsPassportRecognizer | 42-45 | US_PASSPORT (`us_passport_recognizer.py:28`) | no |
| UsSsnRecognizer | 47-50 | US_SSN (`us_ssn_recognizer.py:40`) | yes |
| NhsRecognizer | 64-67 | UK_NHS (`uk_nhs_recognizer.py:39`) | no |
| CryptoRecognizer | 239-240 | CRYPTO (`crypto_recognizer.py:41`) | yes |
| DateRecognizer | 242-243 | DATE_TIME (`date_recognizer.py:91`) | no |
| EmailRecognizer | 245-246 | EMAIL_ADDRESS (`email_recognizer.py:33`) | yes |
| IbanRecognizer | 248-249 | IBAN_CODE (`iban_recognizer.py:74`) | yes |
| IpRecognizer | 251-252 | IP_ADDRESS (`ip_recognizer.py:42`) | yes |
| MedicalLicenseRecognizer | 254-255 | MEDICAL_LICENSE (`medical_license_recognizer.py:37`) | no |
| MacAddressRecognizer | 257-258 | MAC_ADDRESS (`mac_recognizer.py:41`) | no |
| PhoneRecognizer | 260-261 | PHONE_NUMBER (`phone_recognizer.py:52-53`) | yes |
| UrlRecognizer | 263-264 | URL (`url_recognizer.py:39`) | no |
| SpacyRecognizer | added by `add_nlp_recognizer` | engine-supported entities (see below) | yes, emits nothing (expected) |
| api_key_recognizer | `pii_scrubber.py:78-88` | API_KEY | yes |

**How the running set is chosen.** `get_recognizers` keeps the recognizers whose
`supported_entities` contain one of the 8 requested entities. It returns
`list(set(...))`, so the order of recognizers depends on object hashes
(`recognizer_registry.py:136-199`).

**Why SpacyRecognizer is in the running set:**

- **Supported entities:** they are the values of the default
  `MODEL_TO_PRESIDIO_ENTITY_MAPPING`
  (`spacy_nlp_engine.py:93-107`), and that mapping contains `PHONE="PHONE_NUMBER"`
  (`presidio-analyzer/presidio_analyzer/nlp_engine/ner_model_configuration.py:25`).
- **What it emits:** only NER spans whose label, after mapping, is in `entities`
  (`presidio-analyzer/presidio_analyzer/predefined_recognizers/nlp_engine_recognizers/spacy_recognizer.py:107-116`).
  - Labels that are not in the mapping keep their raw name (`spacy_nlp_engine.py:268-276`).
  - `EMAIL` maps to `"EMAIL"`, not `"EMAIL_ADDRESS"` (`ner_model_configuration.py:20`).
- **Expected result:** it emits nothing for us, provided that `en_core_web_sm`
  never produces a `PHONE` label **[outside tree]**. Its OntoNotes label set has
  no `PHONE`.

### 2.3 Effective regex flags

- **Loader-built recognizers:** every `PatternRecognizer` built by the loader runs
  with `global_regex_flags = 26` (`default_recognizers.yaml:3`;
  `recognizers_loader_utils.py:395-397`).
- **Assumption [outside tree]:** in the `regex` module, 26 equals
  IGNORECASE(2) | MULTILINE(8) | DOTALL(16).
- **API_KEY recognizer:** the loader does not build it. It keeps the constructor
  default `re.DOTALL | re.MULTILINE | re.IGNORECASE`
  (`presidio-analyzer/presidio_analyzer/pattern_recognizer.py:47`). That is the
  same set as 26.
- **`re` is the `regex` module:** `pattern_recognizer.py:6`, `iban_recognizer.py:6`.
- **The engine passes no flags to recognizers.** `AnalyzerEngine.analyze` calls
  `recognizer.analyze(text=..., entities=..., nlp_artifacts=...)` without
  `regex_flags` (`analyzer_engine.py:238-240`). So `__analyze_patterns` uses
  `self.global_regex_flags` (`pattern_recognizer.py:191`). The engine's own
  `regex_flags` argument is used only for the allow-list (`analyzer_engine.py:261-264`).
- **Compilation:** patterns are compiled lazily with those flags
  (`pattern_recognizer.py:196-199`). `Pattern.__validate_regex` compiles once
  without flags, only as a validity check
  (`presidio-analyzer/presidio_analyzer/pattern.py:26-32`).
- **Consequence: IGNORECASE applies to every pattern recognizer, including IBAN
  and API_KEY.**
  - IbanRecognizer asks for `re.DOTALL | re.MULTILINE` (`iban_recognizer.py:77`, `:91`).
    The loader overwrites that.
  - DOTALL and MULTILINE have no effect on any of our patterns, because none of
    them contains `.`, `^` or `$` outside a character class or an escape.

### 2.4 Effective context words

| Entity | Context words | Source |
|---|---|---|
| CREDIT_CARD | credit, card, visa, mastercard, cc, amex, discover, jcb, diners, maestro, instapayment | YAML `default_recognizers.yaml:20` (per-language entry, `recognizers_loader_utils.py:126-131`). The class list `credit_card_recognizer.py:27-39` has `"cc "` with a trailing space (`:32`) and is **not** used. |
| EMAIL_ADDRESS | email | `email_recognizer.py:26` (YAML passes `context=None`; constructor fallback `:37`) |
| IP_ADDRESS | ip, ipv4, ipv6 | `ip_recognizer.py:35` (fallback `:46`) |
| CRYPTO | wallet, btc, bitcoin, crypto | `crypto_recognizer.py:34` (fallback `:45`) |
| US_SSN | social, security, ssn, ssns, ssid | `us_ssn_recognizer.py:24-33` (`sec`, `ssn#`, `ss#` are commented out at `:27`, `:30-31`) |
| IBAN_CODE | iban, bank, transaction | `iban_recognizer.py:63` (fallback `:85`) |
| PHONE_NUMBER | phone, number, telephone, cell, cellphone, mobile, call | `phone_recognizer.py:27` (fallback `:39`) |
| API_KEY | none | `PatternRecognizer` sets `self.context = context`, which is `None` (`pattern_recognizer.py:69`). This overwrites the `[]` set at `entity_recognizer.py:57`. The enhancer skips it (`lemma_context_aware_enhancer.py:123-128`). |

---

## 3. Shared pattern-recognizer mechanics

All entities below except PHONE_NUMBER and IBAN_CODE use this loop. IBAN has its
own loop (section 4.6). PHONE uses no regex (section 4.7).

### 3.1 The matching loop

Lines are in `presidio-analyzer/presidio_analyzer/pattern_recognizer.py` (`:179-267`).
Each pattern is run in turn.

1. **Find matches.** `compiled_regex.finditer(text, timeout=REGEX_TIMEOUT_SECONDS)`
   (`:202-204`).
   - The timeout defaults to 60 s and is read from the env var `REGEX_TIMEOUT_SECONDS` (`:21`).
   - `timeout=` exists only in the `regex` module.
   - Matches are non-overlapping per pattern, and validation **never retries a
     shorter match**.
2. **Skip empty matches** (`:216-218`).
3. **Start from the pattern score:** `score = pattern.score` (`:220`).
4. **Validate.** `validate_result(match_text)` (`:222`): True sets the score to
   `MAX_SCORE` 1.0, False sets it to `MIN_SCORE` 0, and None leaves it unchanged
   (`:243-247`). The constants are at `entity_recognizer.py:34-35`.
5. **Invalidate.** `invalidate_result(match_text)` returning True sets the score to 0 (`:249-251`).
6. **Keep** the result only if `score > 0` (`:253-254`).
7. **On `TimeoutError`,** the rest of that pattern is skipped with a warning, and
   results already appended are kept (`:258-264`). This fails open per pattern.
8. **Deduplicate.** `EntityRecognizer.remove_duplicates(results)` runs at the end (`:266`).

The base `validate_result` and `invalidate_result` both return None (`:122-142`).

### 3.2 `EntityRecognizer.remove_duplicates`

Lines are in `presidio-analyzer/presidio_analyzer/entity_recognizer.py` (`:168-200`).

1. `list(set(results))` (`:178`). The hash is
   `hash(f"{start} {end} {score} {entity_type}")`
   (`presidio-analyzer/presidio_analyzer/recognizer_result.py:156-164`), and
   equality compares the indices, the type and the score (`:145-154`).
2. Stable sort by `(-score, start, -(end - start))` (`:179`).
3. Skip any result with `score == 0` (`:183-184`).
4. Drop a result that is contained in an already-kept result **of the same entity
   type** (`:186-195`; `contained_in` at `recognizer_result.py:108-114`). Results of
   different types are never removed here.

**[outside tree]** Python salts `str` hashes per process unless `PYTHONHASHSEED`
is set. When two results tie on score, start and length but differ in type, their
relative order therefore varies between processes.

---

## 4. Per-entity inventory

The portability line in each section answers two questions:
- **(1) RE2:** does the regex use syntax that Go `regexp`/RE2 cannot compile?
- **(2) Library:** is the accept or reject decision made by a library rather
  than by code in the file?

### 4.1 EMAIL_ADDRESS: `EmailRecognizer`

Lines are in `presidio-analyzer/presidio_analyzer/predefined_recognizers/generic/email_recognizer.py`.

| Field | Value |
|---|---|
| Class | `EmailRecognizer(PatternRecognizer)`, `:8` |
| Pattern | `"Email (Medium)"`. Name `:20`, regex `:21`, score **0.5** `:22` |
| Flags | IGNORECASE has no effect (the only letters are inside `\w`) |
| Context | `["email"]` (`:26`) |
| Validator | `validate_result`, `:46-48` |
| Library | `tldextract` (`:3`) |

```
\b((([!#$%&'*+\-/=?^_`{|}~\w])|([!#$%&'*+\-/=?^_`{|}~\w][!#$%&'*+\-/=?^_`{|}~\.\w]{0,}[!#$%&'*+\-/=?^_`{|}~\w]))[@]\w+([-.]\w+)*\.\w+([-.]\w+)*)\b
```

- **Local part:** either one character from the symbol-or-`\w` class, or a first
  character, any run that may include `.`, and a last character.
  - The first and last characters exclude `.`.
  - Consecutive dots inside the run are allowed.
- **`@`:** a literal `[@]`.
- **Domain:** `\w+`, then runs joined by `-` or `.`, with at least one `\.\w+`.
- **Boundaries:** both ends need `\b`. A local part that starts with a symbol
  such as `+` cannot start at that symbol unless a word character precedes it.
- **`validate_result`:** `tldextract.extract(pattern_text).fqdn != ""`, applied to
  the whole `local@domain` match.
  - True gives 1.0. False gives 0, and the result is dropped.
  - There is no `invalidate_result`.
- **Final scores:** only 1.0 or dropped, so context never changes the outcome.

**Portability:**
- **(1) RE2: no.** `\b`, `\w`, `{0,}`, the escaped `\-` and `\.` in classes, and
  `[@]` all compile.
  - The class contains a backtick, so the Go source cannot hold the pattern in a
    raw-string literal.
  - Semantic risk: Unicode `\w`/`\b` (section 7).
- **(2) Library: yes.** The decision is `tldextract` and the Public Suffix List.

### 4.2 IP_ADDRESS: `IpRecognizer`

Lines are in `presidio-analyzer/presidio_analyzer/predefined_recognizers/generic/ip_recognizer.py`.

| Field | Value |
|---|---|
| Class | `IpRecognizer(PatternRecognizer)`, `:7` |
| Patterns | 3 (two share the name `IPv6`, so key fixtures on recognizer and pattern index, not name). Findings carry only the recognizer name, not the pattern, so I2 and I3 differ there only by score (section 8, gaps). |
| Context | `["ip", "ipv4", "ipv6"]` (`:35`) |
| Invalidator | `invalidate_result`, `:55-65` |
| Library | stdlib `ipaddress` (`:1`) |

**`invalidate_result`:**
- The code is `try: ipaddress.ip_address(pattern_text) except ValueError: return True`.
- When the address parses, the method returns **None**, so the pattern score is kept.
- There is no `validate_result`, so IP scores are never forced to 1.0.
- All three patterns share this check.

**I1, `"IPv4"`.** Name `:19`, regex `:20`, score **0.6** `:21`.

```
\b(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\b
```

- Digits are written as explicit `[0-9]`, so non-ASCII digits never match.
- `[01]?[0-9][0-9]?` allows leading-zero octets such as `01`, `001` and `00`.
  `ipaddress` then decides them (section 9).
- IGNORECASE has no effect (there are no letters).

**I2, `"IPv6"`.** Name `:24`, regex `:25`, score **0.6** `:26`.

```
\b(([0-9a-fA-F]{1,4}:){7,7}[0-9a-fA-F]{1,4}|([0-9a-fA-F]{1,4}:){1,7}:|([0-9a-fA-F]{1,4}:){1,6}:[0-9a-fA-F]{1,4}|([0-9a-fA-F]{1,4}:){1,5}(:[0-9a-fA-F]{1,4}){1,2}|([0-9a-fA-F]{1,4}:){1,4}(:[0-9a-fA-F]{1,4}){1,3}|([0-9a-fA-F]{1,4}:){1,3}(:[0-9a-fA-F]{1,4}){1,4}|([0-9a-fA-F]{1,4}:){1,2}(:[0-9a-fA-F]{1,4}){1,5}|[0-9a-fA-F]{1,4}:((:[0-9a-fA-F]{1,4}){1,6})|:((:[0-9a-fA-F]{1,4}){1,7}|:)|fe80:(:[0-9a-fA-F]{0,4}){0,4}%[0-9a-zA-Z]{1,}|::(ffff(:0{1,4}){0,1}:){0,1}((25[0-5]|(2[0-4]|1{0,1}[0-9]){0,1}[0-9])\.){3,3}(25[0-5]|(2[0-4]|1{0,1}[0-9]){0,1}[0-9])|([0-9a-fA-F]{1,4}:){1,4}:((25[0-5]|(2[0-4]|1{0,1}[0-9]){0,1}[0-9])\.){3,3}(25[0-5]|(2[0-4]|1{0,1}[0-9]){0,1}[0-9]))\b
```

- **Shape:** 12 alternatives inside one group, framed by `\b...\b`.
- **Alternation order decides the span.** The first alternative that lets the
  whole pattern match wins. Alternative 2, `([0-9a-fA-F]{1,4}:){1,7}:`, is tried
  before the longer compressed forms, and it succeeds whenever a word character
  follows the `::`.
- **Leading `:`:** the two alternatives that begin with `:` need a word character
  **before** them, to satisfy the leading `\b`.
- **IGNORECASE** affects the literals `fe80` and `ffff`. The hex classes already
  list both cases.

**I3, `"IPv6"` (second pattern with this name).** Name `:29`, regex `:30`, score **0.1** `:31`.

```
::
```

- A bare literal with no `\b`. Flags do not affect it.
- With threshold 0 it survives whenever `ipaddress.ip_address("::")` does not
  raise (expected **[outside tree]**).
- It is dropped by same-type containment when I2 covers the same characters
  (section 3.2).

**Final scores:** 0.6 or 0.1, or with context 0.6+0.35 and max(0.1+0.35, 0.4).

**Portability (all three):**
- **(1) RE2: no.** `{7,7}`, `{3,3}`, `{0,1}`, `1{0,1}`, `0{1,4}` and `%` all
  compile, and every count is under RE2's 1000 limit **[outside tree]**.
  - **[outside tree]** Go `regexp` is leftmost-first like Python, so the
    alternation order carries over.
  - Semantic risk: `\b` only.
- **(2) Library: yes,** `ipaddress.ip_address`.

### 4.3 CREDIT_CARD: `CreditCardRecognizer`

Lines are in `presidio-analyzer/presidio_analyzer/predefined_recognizers/generic/credit_card_recognizer.py`.

| Field | Value |
|---|---|
| Class | `CreditCardRecognizer(PatternRecognizer)`, `:6` |
| Pattern | `"All Credit Cards (weak)"`. Name `:21`, regex `:22` (the trailing `# noqa: E501` is a Python comment), score **0.3** `:23` |
| Flags | none matter (no letters) |
| Context | YAML list (section 2.4) |
| Replacement pairs | `[("-", ""), (" ", "")]` (`:50-52`) |
| Validator | `validate_result` `:63-69`, Luhn `:71-82` |
| Library | none |

```
\b(?!1\d{12}(?!\d))((4\d{3})|(5[0-5]\d{2})|(6\d{3})|(1\d{3})|(3\d{3}))[- ]?(\d{3,4})[- ]?(\d{3,4})[- ]?(\d{3,5})\b
```

- **Leading block:** 4 digits whose first digit is 4, 6, 1 or 3, or 5 followed by 0-5.
- **Remaining groups:** three groups of 3-4, 3-4 and 3-5 digits. Each may be
  preceded by **one** `-` or space, and each separator is independent. Total
  13-17 digits.
- **Negative lookahead:** rejects a start position that is followed by exactly 13
  **contiguous** digits beginning with `1` (the inner `(?!\d)` means no 14th digit).
- **`validate_result`:**
  - `EntityRecognizer.sanitize_value` removes `-` and spaces (`entity_recognizer.py:202-213`).
  - The Luhn check then runs:
    - `digits = [int(d) for d in str(n)]` (`:73-74`);
    - `odd = digits[-1::-2]` (`:77`) and `even = digits[-2::-2]` (`:78`);
    - `checksum = sum(odd) + sum(digit-sum of 2*d for d in even)` (`:79-81`);
    - valid when `checksum % 10 == 0` (`:82`).
  - Pass gives 1.0. Fail gives 0, and the result is dropped.
  - There is no brand or length check and no `invalidate_result`.
- **Final scores:** only 1.0 or dropped, so context never changes the outcome.

**Portability:**
- **(1) RE2: YES.** The nested negative lookahead `(?!1\d{12}(?!\d))` does not compile.
  - Go must strip it and re-check each candidate match. Reject when
    `text[start] == '1'`, the next 12 characters are digits, and the character at
    `start + 13` is not a digit.
  - On a rejection, resume the scan at `start + 1`, not at the match end. That is
    how the backtracking engine retries; inside a digit run no `\b` exists, so the
    effective result is no match in that run.
  - Semantic risk: `\d` is Unicode in `regex` **[outside tree]**, and Python
    `int()` accepts Unicode digits.
- **(2) Library: no.** The Luhn check is written out in the file.

### 4.4 CRYPTO: `CryptoRecognizer`

Lines are in `presidio-analyzer/presidio_analyzer/predefined_recognizers/generic/crypto_recognizer.py`.

| Field | Value |
|---|---|
| Class | `CryptoRecognizer(PatternRecognizer)`, `:21` |
| Pattern | `"Crypto (Medium)"`. Name, regex and score **0.5** all on `:31` |
| Flags | **IGNORECASE matters** |
| Context | `["wallet", "btc", "bitcoin", "crypto"]` (`:34`) |
| Validator | `validate_result`, `:54-73` |
| Library | stdlib `hashlib.sha256` (`:1`); base58 and bech32 are in the file |

```
(bc1|[13])[a-zA-HJ-NP-Z0-9]{25,59}
```

- **No `\b` at either end,** so the pattern matches inside longer tokens.
- **Greedy tail:** `{25,59}` is greedy and nothing follows it. A match that fails
  validation is not retried shorter; the scan resumes after the match end.
- **IGNORECASE:**
  - `bc1` also matches `BC1`, `Bc1` and `bC1`.
  - The class excludes uppercase `I` and `O` but includes `a-z`, so case folding
    lets `I` and `O` through. The class is effectively a case-insensitive `[a-z0-9]`.

**`validate_result`, branch 1:** the match starts with `"1"` or `"3"` (`:61`).
- `__decode_base58(str.encode(pattern_text))` (`:64`, `:75-84`):
  - Alphabet `123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz` (`:77`).
  - Leading `1`s are stripped (`:79`) and counted back as leading zero bytes (`:84`).
  - A byte outside the alphabet (`0 O I l` or non-ASCII UTF-8) makes `bytes.index`
    raise `ValueError` (`:83`), which returns False (`:67-68`).
- Checksum: `sha256(sha256(b[:-4]).digest()).digest()[:4] == b[-4:]` (`:65-66`).
- There is no decoded-length or version-byte check.

**`validate_result`, branch 2:** the match starts with lowercase `"bc1"` (`:69`).
- `validate_bech32_address` (`:135-141`) calls `bech32_decode` (`:115-133`). It rejects:
  - any character with `ord < 33` or `> 126`, or **mixed case** (`:118-121`);
  - after lowercasing, `pos = rfind("1")` with `pos < 1`, `pos + 7 > len` or
    `len > 90` (`:122-125`);
  - any data character not in `CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"`
    (`:17`, `:126`).
- Checksum: `bech32_polymod(hrp_expand(hrp) + data)` (`:86-113`). Constant `1`
  (BECH32) or `0x2BC830A3` (BECH32M, `:18`) is accepted.
- There is no witness-version, program-length or `hrp == "bc"` check.

**Otherwise False** (`:73`). This covers `BC1...`/`Bc1...`, which the IGNORECASE
regex matches but `startswith("bc1")` rejects.

**Final scores:** only 1.0 or dropped.

**Portability:**
- **(1) RE2: no.** Go needs `(?i)` to reproduce the folding.
- **(2) Library: partial.** `sha256` maps to Go `crypto/sha256`. Base58 uses
  Python big ints, which map to `math/big`. Bech32 is written out in the file.

### 4.5 US_SSN: `UsSsnRecognizer`

Lines are in `presidio-analyzer/presidio_analyzer/predefined_recognizers/country_specific/us/us_ssn_recognizer.py`.

| Field | Value |
|---|---|
| Class | `UsSsnRecognizer(PatternRecognizer)`, `:7` |
| Token | `<SSN>` (`pii_scrubber.py:140`) |
| Flags | none matter (no letters, `^`, `$` or `.`) |
| Context | section 2.4 |
| Invalidator | `invalidate_result`, `:53-82` |
| Library | none |

| Pattern | Score | Line |
|---|---|---|
| `SSN1 (very weak)` | 0.05 | `:17` |
| `SSN2 (very weak)` | 0.05 | `:18` |
| `SSN3 (very weak)` | 0.05 | `:19` |
| `SSN4 (very weak)` | 0.05 | `:20` |
| `SSN5 (medium)` | 0.5 | `:21` |

The regexes, in order SSN1 to SSN5:

```
\b([0-9]{5})-([0-9]{4})\b
\b([0-9]{3})-([0-9]{6})\b
\b(([0-9]{3})-([0-9]{2})-([0-9]{4}))\b
\b[0-9]{9}\b
\b([0-9]{3})[- .]([0-9]{2})[- .]([0-9]{4})\b
```

**No `validate_result`.**

**`invalidate_result`** returns True, and the match is dropped, when any of these hold:
1. More than one distinct delimiter from `.`, `-` and space appears (`:60-67`).
   This rejects SSN5 matches with mixed delimiters.
2. All digits are the same (`:69-72`). The digits are the characters for which
   `c.isdigit()` is true.
3. `digits[3:5] == "00"` or `digits[5:] == "0000"` (`:74-76`). These are digit
   positions, so the rule also applies to the SSN1 (5-4) and SSN2 (3-6) shapes.
4. The digits start with `"000"`, `"666"`, `"123456789"`, `"98765432"` or
   `"078051120"` (`:78-80`).

There is no rule for 9xx area numbers.

**Overlap between patterns:** `900-43-2378` matches SSN3 (0.05) and SSN5 (0.5) on
the same span. The recognizer's `remove_duplicates` keeps the 0.5 result.

**Final scores:**
- 0.05 for SSN1-4 and 0.5 for SSN5.
- With context: `max(0.05+0.35, 0.4)` = 0.4, and 0.5+0.35 = 0.85.
- Threshold 0 means 0.05 hits are redacted.

**Portability:**
- **(1) RE2: no.** Semantic risk: Unicode `\b`.
- **(2) Library: no.**

### 4.6 IBAN_CODE: `IbanRecognizer`

Lines are in `presidio-analyzer/presidio_analyzer/predefined_recognizers/generic/iban_recognizer.py`.

| Field | Value |
|---|---|
| Class | `IbanRecognizer(PatternRecognizer)`, `:25` |
| Pattern | `"IBAN Generic"`, score **0.5** (`:55-60`; regex literals `:57-58`) |
| Flags | **IGNORECASE (overwritten to 26)**. The class asks for `re.DOTALL \| re.MULTILINE` (`:77`, passed at `:91`), and the loader overwrites it (section 2.3). |
| Context | `["iban", "bank", "transaction"]` (`:63`) |
| `exact_match` | False (`:75`), so `self.BOSEOS = ()` (`:83`) |
| Replacement pairs | `[("-", ""), (" ", "")]` (`:81`) |
| Validator | `validate_result`, `:95-114` |
| Library | none |

Source, two adjacent raw literals (`:57-58`):

```
            r"(?<![A-Z0-9])([A-Z]{2}[0-9]{2}(?:[ -]?[A-Z0-9]{4}){2,6})"
            r"((?:[ -]?[A-Z0-9]{4})?)((?:[ -]?[A-Z0-9]{1,3})?)(?![A-Z0-9])",
```

Concatenated:

```
(?<![A-Z0-9])([A-Z]{2}[0-9]{2}(?:[ -]?[A-Z0-9]{4}){2,6})((?:[ -]?[A-Z0-9]{4})?)((?:[ -]?[A-Z0-9]{1,3})?)(?![A-Z0-9])
```

- **Case folding:** under IGNORECASE, lowercase letters match `[A-Z]`, and the
  lookbehind and lookahead also exclude lowercase letters.
- **Length:** at least 12 and at most 35 alphanumerics:
  2 + 2 + 4×{2..6} + {0, 4} + {0..3}.

**Own match loop** (`__analyze_patterns`, `:132-208`; `analyze` ignores its
`regex_flags` argument, `:116-130`):
- It runs `re.finditer(pattern.regex, text, flags=self.global_regex_flags,
  timeout=...)` (`:146-152`).
- For each match it tries capture groups 3, 2 and 1 in that order (`:155`):
  - `start` is always the start of the whole match (`:156`).
  - `end = span(grp)[1] if span(grp)[1] > 0 else span(0)[1]` (`:157-161`).
  - It validates `text[start:end]` (`:170`). True gives 1.0, False gives 0, and
    None keeps 0.5 (`:191-195`).
  - It appends the first candidate with a score above 0, then stops (`:197-199`).
- **Effect:** each match yields its longest validating prefix, ending at the end of
  group 3, 2 or 1. `finditer` resumes after the **whole** match, so trailing
  characters that the fallback dropped are never rescanned.
- `invalidate_result` is never called, and there is no per-recognizer
  `remove_duplicates`.
- A `TimeoutError` skips the pattern (`:200-206`).

**`validate_result`:**
1. `sanitize_value` removes `-` and spaces (`:96-99`).
2. **Checksum** (`:100-103`, `:210-218`):
   - Build `(iban[:2] + "00" + iban[4:]).upper()` (`:216`) and move the first four
     characters to the end (`:212`).
   - Translate with `LETTERS`: `0-9` map to `"0"`-`"9"` and `A-Z` map to
     `"10"`-`"35"` (`:65-67`).
   - Compute `f"{98 - (int(n) % 97):0>2}"` (`:218`) and compare it with
     `pattern_text[2:4]`.
   - The computed value is always in 02-98, so check digits `00`, `01` and `99` never pass.
3. **Format check.** If the checksum is valid, `__is_valid_format(text, ())` runs
   (`:107`, `:220-243`):
   - The country lookup `iban[:2] in regex_per_country` is **case-sensitive**
     (`:226-227`).
   - It uses `re.match(country_regex, iban, flags=re.DOTALL | re.MULTILINE)`
     (`:224`, `:232-233`), which is case-sensitive.
   - `bos_eos` is empty, so no `^`/`$` is added (`:229-230`). This makes it a
     **prefix check**: the country length is a minimum, not an exact length.
4. **Result:**
   - The format check passes: **True** (score 1.0).
   - It fails, but the upper-cased text passes (`:109-110`): **None**, so the
     score stays **0.5**. This path is reachable for lowercase or mixed-case input.
   - Otherwise (unknown country or wrong layout): False.
5. **Errors:** a `ValueError`, for example `int()` on a character `LETTERS` does
   not map, returns False (`:112-114`). A timeout in the format check returns
   False (`:235-241`).

**Final scores:** 1.0; 0.5 on the None path, or 0.85 with context; or dropped.

**Country format table.** Lines are in
`presidio-analyzer/presidio_analyzer/predefined_recognizers/generic/iban_patterns.py`.
The building blocks (`:12-30`):

```
CC = "[A-Z]{2}"  # country code
CK = "[0-9]{2}[ ]?"  # checksum
BOS = "^"
EOS = "$"  # end of string

A = "[A-Z][ ]?"
A2 = "([A-Z][ ]?){2}"
A3 = "([A-Z][ ]?){3}"
A4 = "([A-Z][ ]?){4}"

C = "[a-zA-Z0-9][ ]?"
C2 = "([a-zA-Z0-9][ ]?){2}"
C3 = "([a-zA-Z0-9][ ]?){3}"
C4 = "([a-zA-Z0-9][ ]?){4}"

N = "[0-9][ ]?"
N2 = "([0-9][ ]?){2}"
N3 = "([0-9][ ]?){3}"
N4 = "([0-9][ ]?){4}"
```

- **Table:** `regex_per_country` (`:32-173`) has 70 entries of the form
  `"(XX)" + CK + <blocks>`. `CC` is defined but unused.
  - Example (`:78`): `"DE": "(DE)" + CK + N4 + N4 + N4 + N4 + N2`.
  - The optional `[ ]?` never matters, because spaces are removed before the check.
- **Countries:** AL AD AT AZ BH BY BE BA BR BG CR HR CY CZ DK DO TL EE FO FI FR GE
  DE GI GR GL GT HU IS IE IL IT JO KZ XK KW LV LB LI LT LU MT MR MU MD MC ME NL MK
  NO PK PS PL PT QA RO SM SA RS SK SI ES SE CH TN TR AE GB VA VG.
  - Any other country always fails, so it is never redacted. Examples: UA, EG, RU.
- **Minimum length after removing separators,** summed from the blocks:

| Length | Countries |
|---|---|
| 15 | NO |
| 16 | BE |
| 18 | DK FO FI GL NL |
| 19 | MK SI |
| 20 | AT BA EE KZ LT LU XK |
| 21 | HR LI LV CH PT |
| 22 | BH BG CR GE DE IE ME RS VA GB |
| 23 | TL GI IL AE |
| 24 | AD CZ MD PK RO SA SK ES SE TN VG |
| 25 | PS QA |
| 26 | IS TR |
| 27 | FR GR IT MR MC SM |
| 28 | AL AZ BY CY DO GT HU LB MU PL |
| 29 | BR |
| 30 | JO KW |
| 31 | MT |

- **Comment and regex disagree.** The regex is what runs:
  - MU (`:119-120`): the comment says 3a; the regex ends `N3 + A`, which is one letter.
  - PT (`:139-140`): the comment says 21n; the regex is `N4*4 + N`, which is 17.
  - QA (`:141-142`): the comment says 4a,21c; the regex is `A4 + C4*4 + C`.

**Portability:**
- **(1) RE2: YES.** The lookbehind `(?<![A-Z0-9])` and the lookahead `(?![A-Z0-9])`
  do not compile.
  - Checking the neighbouring characters is not enough. Python backtracks through
    the `{2,6}` repeat and the two optional groups until the lookahead holds. Go
    has to search those split points itself, then apply the 3, 2, 1 group fallback.
  - The country regexes compile in RE2. They must be anchored at the start only
    (`re.match` semantics) and must stay case-sensitive.
- **(2) Library: no.** Go needs `math/big` or chunked mod-97 arithmetic.

### 4.7 PHONE_NUMBER: `PhoneRecognizer`

Lines are in `presidio-analyzer/presidio_analyzer/predefined_recognizers/generic/phone_recognizer.py`.

| Field | Value |
|---|---|
| Class | `PhoneRecognizer(LocalRecognizer)`, `:15`. It is not a `PatternRecognizer`, so no flags apply and the overwrite skips it. |
| Patterns | none |
| Score | `SCORE = 0.4` (`:26`), the same for every result (`:90`). There is no validator. |
| Context | section 2.4 |
| Regions | `DEFAULT_SUPPORTED_REGIONS = ("US", "UK", "DE", "FE", "IL", "IN", "CA", "BR")` (`:28`; default `:35`) |
| Leniency | `1` (`:36`). The docstring says 0 is most lenient and 3 strictest (`:22-23`). |
| Library | phonenumbers 9.0.26 (`:3-4`) |

**Detection** (`:55-83`):
- For each region, in order: `phonenumbers.PhoneNumberMatcher(text, region,
  leniency=1)` (`:68-71`).
- Each match is then parsed with `phonenumbers.parse(...)` without a region, and
  `region_code_for_number` is called (`:73-74`).
  - On `NumberParseException`, the same result is appended anyway (`:78-81`).
  - So parsing only changes the explanation text (`:100-106`), never the span or
    the score.
  - Reassigning `region` at `:74` does not affect the matcher, which was already
    built for that region.
- The `entities` argument is ignored.
- All regions' results go through `remove_duplicates` (`:83`):
  - Identical spans collapse.
  - A span contained in a larger span from another region is dropped.
  - Partly overlapping spans both survive, and the anonymizer then unions them
    (section 5.4).

**[outside tree]**
- Leniency 1 is `Leniency.VALID`.
- `"UK"` and `"FE"` are not ISO region codes (the UK is `"GB"`). Their passes
  probably find only numbers written in `+CC` international form.
- The matcher's candidate extraction and VALID checks decide every span.

**Final scores:** 0.4, or 0.75 with context.

**Portability:**
- **(1) RE2:** not applicable. There is no Presidio regex; the library's internal
  patterns are out of scope.
- **(2) Library: yes,** entirely.
  - **[outside tree]** The common Go libphonenumber port has no
    `PhoneNumberMatcher` (findNumbers) equivalent, as far as is known.
  - This is the largest divergence item (section 7).

### 4.8 API_KEY: custom `PatternRecognizer`

Lines are in `futureagi/tracer/utils/pii_scrubber.py`.

| Field | Value |
|---|---|
| Construction | `PatternRecognizer(supported_entity="API_KEY", name="api_key_recognizer", patterns=[...])` (`:78-88`) |
| Pattern | `"api_key"`, regex `:84`, score **0.9** `:85` |
| Flags | constructor default `DOTALL \| MULTILINE \| IGNORECASE` (`pattern_recognizer.py:47`) |
| Context | none (`None`; section 2.4) |
| Validator | none |
| Library | none |

```
\b(?:sk|pk)[-_](?:live|test|prod)[-_][A-Za-z0-9]{20,}\b
```

- **IGNORECASE:** `SK_LIVE_...` and `Pk-Test-...` match.
- **`find_pii_basic` differs.** It uses the same regex with stdlib `re` and **no**
  IGNORECASE (`:403-406`, `:471-479`). This path is out of scope here.
- **Trailing boundary:**
  - If the body is followed by a word character outside the body class, such
    as `_`, there is no trailing `\b` and no match.
  - A trailing `-`, `.`, space or end of text allows the match.
  - The minimum body is 20 characters.
- **Final score:** 0.9, never boosted.

**Portability:**
- **(1) RE2: no.** The Go equivalent is `(?i)` plus the same pattern.
  - Semantic risks: Unicode `\b` and case folding of `K` (U+212A) and `ſ` (U+017F).
- **(2) Library: no.**

---

## 5. Engine behaviours

### 5.1 `AnalyzerEngine.analyze` order

Lines are in `presidio-analyzer/presidio_analyzer/analyzer_engine.py` (`:206-269`).

1. Select recognizers (`:208-213`).
2. **Run spaCy before any regex** (`:222-223`). spaCy's E088 (text too long) is
   raised here **[outside tree]**.
3. Run each recognizer (`:231-245`).
4. Context enhancement (`:247-249`, `:271-330`).
   - The recognizer-level `enhance_using_context` is the base method, which returns
     its input unchanged (`entity_recognizer.py:92-119`).
   - The engine-level `LemmaContextAwareEnhancer()` is built at `:106-111`.
5. `remove_duplicates` across all recognizers (`:258`).
6. `__remove_low_scores` (`:259`, `:332-346`). The threshold is
   `default_score_threshold=0` (`:56`) and the filter is `score >= threshold`.
   **Nothing is filtered by score.** Zeros were already removed.
7. The allow-list step is skipped, because none is passed (`:261-264`).

### 5.2 Context enhancer

Lines are in `presidio-analyzer/presidio_analyzer/context_aware_enhancers/lemma_context_aware_enhancer.py`.

- **Defaults** (`:35-42`):
  - `context_similarity_factor=0.35`, `min_score_with_context_similarity=0.4`;
  - `context_prefix_count=5`, `context_suffix_count=0`;
  - `context_matching_mode="substring"`.
  - `MAX_SCORE=1.0` (`context_aware_enhancers/context_aware_enhancer.py:26`).
- **Input:** the results are deep-copied (`:84`).
- **Skips** (`:123-135`): recognizers with an empty or `None` context, and
  results already flagged as boosted.
- **Start token** (`:277-309`): the first token with `idx == start`, or with
  `start < idx + len(token)`. If there is none, a `ValueError` is raised. In
  strict mode the wrapper turns it into `PIIScrubError`.
- **Window** (`_add_n_words`, `:333-348`):
  - Backward: starting **at** the entity's first token and walking back, collect
    up to `5 + 1 = 6` lemmas that appear in `nlp_artifacts.keywords`. Non-keywords
    are skipped, so the walk can go arbitrarily far back, across sentences.
  - Forward: starting **at** the same token, collect `0 + 1 = 1` keyword lemma.
    If that token is not a keyword, the walk continues forward to the next
    keyword after that token, which can still be inside the entity span.
  - The combined list is deduplicated with `set` (`:273`).
- **Keywords** (`presidio-analyzer/presidio_analyzer/nlp_engine/nlp_artifacts.py:41-70`):
  lower-cased lemmas that are not spaCy stopwords or punctuation, not `-PRON-` and
  not `be`, then split on `:`.
  - Membership is tested on the **unsplit** lower-cased lemma (`:343-345` of the
    enhancer), so a lemma containing `:` never counts.
  - Lemmas come from `token.lemma_`, and offsets from `token.idx`
    (`spacy_nlp_engine.py:200-217`). Stopword and punctuation lookups go through
    `vocab[...]` (`spacy_nlp_engine.py:175-189`).
- **Match:** the recognizer's context words are tried in order. A word is a hit
  if it is a case-insensitive **substring** of any window lemma (`:190-218`).
  - So `ip` matches `zip`, `ship` and `description`, `call` matches `recall`, and
    `cc` matches `account`.
- **Boost** (`:150-153`): `score += 0.35`, then `max(score, 0.4)`, then
  `min(score, 1.0)`. Go must use the same float64 operations in the same order.

**Effect on text:**
- Scores change the scrubbed text **only** in equal-span conflicts between
  different types (section 5.4, phase 2).
- The threshold is 0, `remove_duplicates` acts within a type only, phase 1 and
  the whitespace merge ignore score, and phase 2 compares scores only for equal
  indices.
- This is an inference chained from the cited code. Pin it with fixture pairs
  that differ only by a context word.

### 5.3 Analyzer result order

- The result order is the `remove_duplicates` order (section 3.2).
- Ties on (score, start, length) keep set order, which depends on the hash seed.
- The anonymizer re-sorts.

### 5.4 Anonymizer

Lines are in `presidio-anonymizer/presidio_anonymizer/anonymizer_engine.py`,
unless named otherwise.

**Entry** (`:29-109`):
1. Copy the results into anonymizer `RecognizerResult`s (`:88`, `:254-266`).
2. Stable sort by `(start, end)` (`:92`).
3. Conflict removal with the default `MERGE_SIMILAR_OR_CONTAINED` (`:34-36`,
   `:94-96`). The scrubber passes no strategy.
4. Whitespace merge (`:98-100`).
5. Add the `DEFAULT` operator (`:102`, `:243-252`).
6. `_operate` (`:104-109`).

**Phase 1, same-type merge** (`:142-168`):
- **Order:** for each result in sorted order, remove it from `other_elements`.
  That list holds the later items first, followed by the items already kept,
  which are re-appended at the end.
- **Merge:** find the **first** other element of the same type with
  `intersects != 0`, then grow it in place: `start=min`, `end=max`, `score=max`
  (`:157-159`). The current result is dropped.
- **Touching spans** (`end == start`) intersect 0, so they are **not** merged
  (`presidio-anonymizer/presidio_anonymizer/entities/engine/recognizer_result.py:126-139`).
- Spans are mutated in place, so the list may no longer be sorted afterwards.

**Phase 2, conflicts across types** (`:170-186`):
- A result is dropped if it `has_conflict` with any remaining element
  (`:237-241`; `has_conflict` at `entities/engine/recognizer_result.py:93-106`).
  - With equal indices, the conflict is `self.score <= other.score`.
  - Otherwise, the conflict is `other.contains(self)`.
- **(i) Containment:** a span contained in a span of **any** type is dropped.
- **(ii) Equal span:** the lower score loses. **At equal score, the element that
  comes earlier in the list loses.**
  - That order comes from the stable sort over the analyzer order, which depends on
    the hash seed. **This is a determinism hazard.**
- **(iii) Partial overlap:** when spans of different types only partly overlap,
  both survive.
- **`REMOVE_INTERSECTIONS`** (`:192-213`) does not run.

**Whitespace merge** (`:216-230`):
- For **consecutive list elements of the same type**,
  `re.search(r"^( )+$", text[prev.end:cur.start])` is tested. On a match, the
  previous element is removed and `cur.start = prev.start`.
- This uses **stdlib `re`** (`:4`).
  - Only U+0020 counts; tab, NBSP and newline do not.
  - **[outside tree]** Stdlib `$` without MULTILINE also matches before a final
    `"\n"`. So a gap of `" \n"` **merges and swallows the newline**.
- There is no merge across an entity of another type in between.

**Application order and the replace operator:**
- **Order:** `sorted(entities, reverse=True)` orders by start, then end, descending
  (`presidio-anonymizer/presidio_anonymizer/core/engine_base.py:45`;
  `__gt__` at `entities/engine/recognizer_result.py:52-61`).
- **Operator lookup:** by entity type, falling back to `DEFAULT`
  (`engine_base.py:53-55`, `:109-121`). It is called with a copy of the params plus
  `entity_type` (`:98-105`).
- **Replace:** `Replace.operate` returns `new_value` when it is truthy, otherwise
  `<ENTITY_TYPE>` (`presidio-anonymizer/presidio_anonymizer/operators/replace.py:14-19`).
- **`TextReplaceBuilder`**
  (`presidio-anonymizer/presidio_anonymizer/core/text_replace_builder.py:29-49`):
  - `end = min(end, last_replacement_index)`, then `last_replacement_index = start`,
    then `output = output[:start] + new + output[end:]`.
  - For a partial overlap across types (`s1 < s2 < e1 < e2`), the result is
    `text[:s1] + tok1 + tok2 + text[e2:]`.
  - Bounds are checked against `len(original)` (`:51-58`).
- **Offsets:** all slicing is on Python `str`, so **every offset is in code points**.
  - `mixed-partial-overlap-01` is meant to pin one cross-type partial overlap
    from the real recognizers (CREDIT_CARD and US_SSN overlapping partly). The
    Go port should still cover the clipping rule with its own unit tests.

### 5.5 Score summary

These scores reach the anonymizer.

| Entity | Without context | With context |
|---|---|---|
| CREDIT_CARD | 1.0 | 1.0 |
| EMAIL_ADDRESS | 1.0 | 1.0 |
| CRYPTO | 1.0 | 1.0 |
| IBAN_CODE | 1.0 (or 0.5 on the None path) | 1.0 (or 0.85) |
| US_SSN | 0.05 (SSN1-4) or 0.5 (SSN5) | 0.4 or 0.85 |
| IP_ADDRESS | 0.6 or 0.1 | 0.6+0.35 or max(0.1+0.35, 0.4) |
| PHONE_NUMBER | 0.4 | 0.75 |
| API_KEY | 0.9 | 0.9 |

**Equal-score ties across types are possible.** Example: a context-boosted weak
SSN (0.4) against an unboosted phone (0.4) on the same span.

---

## 6. Wrapper behaviours

Bare line numbers are in `futureagi/tracer/utils/pii_scrubber.py`.

The Go collector checks all three layers in `fi-collector/pkg/piiscrub/`:
`golden_test.go:124-190` checks `strings`, and `golden_layers_test.go:234-321`
checks `values` and `attributes`. The rules below describe Python. The collector
walks values and attributes itself; see `DIVERGENCES.md` for differences.

### `scrub_pii_in_string` (`:290-332`)

- **Early return:** an empty string is returned as is. So is any text when the
  engines are unavailable (`:298-299`), even with `strict=True`. The batch entry
  checks the engines separately (`:1107-1116`).
- **Strict errors** (`:317-330`):
  - `UnicodeError` → `"undecodable"` → `UNSCANNABLE_VALUE` (`:283-284`, `:325`).
  - `ValueError` whose message contains `"E088"` → `"too_long"` →
    `UNSCANNABLE_VALUE` (`:48`, `:285-286`, `:325`).
  - Other exceptions → `PIIScrubError`, raised `from None` (`:328-330`).
- **Non-strict:** errors return the original text (`:331-332`).
- **`UNSCANNABLE_VALUE`** is `"[REDACTED: could not be scanned]"` (`:50`).

### `scrub_pii_in_value` (`:882-898`)

`_scrub_value` (`:775-832`) walks the value recursively. `_scrub_text` (`:735-743`)
calls `scrub_pii_in_string`, reusing results by text and strictness when given a cache.

**`str` values:**
1. **Media.** Only a whole base64 data URI of image, audio, video or
   `application/octet-stream` media can keep its payload. The header, including
   the comma, is scanned (`:781-787`). A prefix alone is not enough.
   - `_MEDIA_DATA_URI` (`:561-566`) requires MIME tokens, a literal `;base64,`
     and a non-empty payload in the standard alphabet with up to two padding
     characters. `_media_payload_start` (`:638-668`) checks the whole string and
     requires a payload length divisible by four.
   - SVG is text. For types listed in `_MEDIA_SIGNATURES` the first decoded bytes
     must match the declared type. Other eligible types need at least 256 payload
     characters (`:595-635`, `:656-668`).
2. **JSON.** Otherwise `_loads_json` (`:746-761`) parses the string and notes
   whether any object repeated a key. The last value wins at the first position.
   - Only a `dict` or `list` result is scrubbed recursively. If nothing changed
     and no key was repeated, the original text is kept (`:788-796`). Otherwise
     `_dumps_json` uses `json.dumps` with `ensure_ascii=False`, falling back to
     ASCII escapes if the result cannot be encoded as UTF-8 (`:764-772`).
   - JSON scalars, syntax errors and `TypeError` fall through to a raw scan of
     the original string. Other `ValueError`s and `RecursionError` in this step
     give `UNSCANNABLE_VALUE` in strict mode and a raw scan otherwise (`:797-806`).

**`dict` values,** in insertion order (`:807-823`):
- Only `str` keys are scanned, as plain text without JSON or media handling
  (`:811-814`). In strict mode a key can become `UNSCANNABLE_VALUE`.
- **Suffix rule for changed keys** (`:815-821`):
  1. `suffix = next_suffix.get(base, 2)`.
  2. While `name in value` (the **original** dict, including keys not yet
     processed) or `name in scrubbed`, set `name = f"{base}_{suffix}"` and
     increment `suffix`.
  3. Store `next_suffix[base] = suffix`.
- Unchanged keys are never suffixed. Each value is scrubbed recursively.

**`list` values:** scrubbed element by element into a new list (`:824-825`).

**Integer leaves** (`:826-832`, `_may_be_pii_number` `:720-727`; rationale
`:677-711`). An `int` other than a `bool` is scanned as decimal text only when:

- it has 11 to 19 digits (`10**10 <= n < 10**19`, `:713-714`, `:723-724`); and
- it is outside every epoch window. For each scale `s` in `1`, `10**3`, `10**6`,
  `10**9` (seconds, milliseconds, microseconds, nanoseconds), the excluded range
  is `946_684_800 * s <= n < 2**31 * s`, from 2000-01-01T00:00:00Z up to but
  not including 2038-01-19T03:14:08Z (`:715-717`, `:725-727`).

Negative integers, booleans, floats and `None` are never scanned as numbers.
Only a changed scan result replaces the integer with a string; otherwise the
integer keeps its type (`:826-832`). This applies inside parsed JSON objects and
arrays too, not to a string of digits scanned as raw text. In `expected.json`,
`attr-content-int-01` keeps `42` and replaces the 16-digit card number with
`"<CREDIT_CARD>"`; `value-int-01` also becomes `"<CREDIT_CARD>"`.

The collector applies the same guards to native integers and integer leaves
in parsed JSON (`fi-collector/pkg/piiscrub/value.go:271-285`, `value.go:491-501`,
`value.go:542-571`).

### `scrub_span_attributes` (`:1048-1054`)

`_scrub_attributes` keeps top-level names and selects values (`:1000-1026`):

- Non-empty strings under the two call-number keys become `<PHONE_NUMBER>`
  before the content check (`:837`, `:1009-1015`). Retained skill metadata has
  its own rule: scrub the object except for three source ids, or scrub a
  non-dict value whole (`:971-997`, `:1016-1017`).
- Content keys, `metadata`, `user.metadata` and column sources such as
  `llm.model_name` select the whole value, including nested dict keys. The
  column-source rule also matches the `langfuse.observation.model.` prefix
  (`:841-879`, `:1018-1023`).
- Under other keys, `_scrub_nested` walks dicts, lists and JSON text of either.
  It checks nested names and dotted paths for content, and dotted paths for
  column sources. A container past eight levels is scrubbed whole (`:901-968`,
  `:1024-1025`).

### `_is_content_key` (`:257-265`)

This Python predicate has no prefix rule. It is only one of the checks above.

1. `key.lower()` (`:259`): Python's Unicode lowercasing.
2. **Exact names first** (`_CONTENT_KEYS_EXACT`, `:185-228`; checked at
   `:260-261`). The lower-cased key is looked up in a set of 36 lower-case names,
   so each name matches in any letter case. A key in the set is content whatever
   the rules below say:
   - `fi.llm.input`, `fi.llm.output`, `raw.input`, `raw.output`, `query`,
     `response`;
   - `gen_ai.choice`, `gen_ai.tool.call.arguments`, `gen_ai.tool.call.result`,
     `gen_ai.tool.description`, `gen_ai.tool.definitions`,
     `gen_ai.agent.description`, `gen_ai.system_instructions`;
   - `gen_ai.audio.transcript`, `gen_ai.voice.transcript`, `gen_ai.voice.summary`,
     `gen_ai.voice.from_number`, `gen_ai.voice.to_number`;
   - `gen_ai.retrieval.query`, `gen_ai.retrieval.documents`,
     `gen_ai.reranker.query`, `gen_ai.reranker.input_documents`,
     `gen_ai.reranker.output_documents`;
   - `gen_ai.computer_use.text`, `gen_ai.computer_use.result`,
     `gen_ai.evaluation.explanation`, `gen_ai.guardrail.result`,
     `gen_ai.guardrail.modified_output`;
   - `fi.external.skill_read.name` (`READ_NAME`) and
     `langfuse.observation.skills_available` (`NATIVE_AVAILABILITY`), imported
     at `:23-27` and used at `:215-219` (see `skill_attributes.py:5-9`);
   - names other conventions use for these attributes (`:220-226`): `llm.tools`,
     `audio.transcript`, `retrieval.documents`, `reranker.query`,
     `reranker.input_documents`, `reranker.output_documents`.

   So `gen_ai.choice` is content in `attr-event-choice-01`, and the skill-read
   name is content despite its `.name` suffix. `gen_ai.voice.from_number` and
   `gen_ai.voice.to_number` are also the `_PHONE_NUMBER_KEYS` (`:837`).
3. **Structural suffix check** (`_STRUCTURAL_KEY_SUFFIXES`, `:243-254`; checked at
   `:263-264`). A remaining key ending in any of these is not content:
   - `.role`, `.kind`, `.model`, `.name`, `.type`, `.status`;
   - `.finish_reason`, `.tool_call_id`;
   - `.function.name`, `.embedding.model`.
4. **Then a substring check** (`_CONTENT_KEY_SUBSTRINGS`, `:230-241`; checked at
   `:265`) for any of:
   - `input.value`, `output.value`;
   - `.content`, `.text`, `.body`;
   - `message`, `user.query`, `completion`, `prompt`;
   - `function.arguments` (tool-call arguments under any prefix).

   So `llm.token_count.prompt` and `http.request.body.size` count as content.

The collector's `IsContentKey` has the same suffix and substring lists. Its
34 exact names omit the two skill keys. It also accepts `span.input`,
`span.output` and case-sensitive adapter prefixes before the suffix check
(`fi-collector/pkg/piiscrub/keys.go:8-43`, `keys.go:55-147`). The collector
uses that predicate for span and resource attributes, but selects every event
attribute value (`fi-collector/pkg/piiscrub/traces.go:38-61`).

### Batch path (`:1093-1144`)

- Only spans whose project has redaction enabled are scrubbed. The batch uses
  a separate cache per project (`:1121-1127`).
- The attribute rule runs in strict mode on `attributes`, `resource["attributes"]`
  and `resource_attributes` when they are dicts (`:1128-1140`).
- For an `events` list, `_scrub_events` scrubs every value in each event's
  attribute dict strictly, not just content keys (`:1081-1090`, `:1141-1144`).
  The golden corpus tests attribute dicts, not this batch path.

### Out of scope

The corpus does not call `scrub_pii_in_id` (`:343-383`), `find_pii`,
`find_pii_basic`, `cut_clear` or `redact` (`:436-514`). `find_pii` adds `PERSON`
and `LOCATION` (`:388`, `:451-455`); `find_pii_basic` uses its own fixed-shape
patterns (`:398-421`, `:471-484`).

---

## 7. Known Go divergence candidates

These are design recommendations, not a list of current differences. For the
collector's choices see `fi-collector/pkg/piiscrub/DIVERGENCES.md`. The
recommendation column uses two options:
- **Port:** port the behaviour to Go and check it against the golden file.
- **Narrow:** leave the behaviour out of the port's scope and record the
  divergence.

| # | Item | Why it diverges | Recommendation |
|---|---|---|---|
| 1 | PHONE_NUMBER detection | Entirely `phonenumbers.PhoneNumberMatcher` with 8 regions, leniency 1, and the non-ISO "UK" and "FE" codes. **[outside tree]** The Go libphonenumber port is not known to have a matcher, and its metadata version must match 9.0.26. | **Narrow.** Exclude PHONE from the first Go entity set, unless a matcher port is checked against the golden phone fixtures. |
| 2 | Scores that depend on context | The enhancer needs spaCy lemmas, stopwords and tokenization, which Go does not have. | **Narrow for scores.** Compare Go on scrubbed text and spans, not scores. Keep equal-span cross-type ties out of the `strings` corpus; the test's tie guard fails on them. |
| 3 | Lookarounds: IBAN lookbehind/lookahead, credit-card nested lookahead | RE2 has no lookaround. | **Port.** Emulate in code (sections 4.3 and 4.6). Golden boundary fixtures are required. |
| 4 | Unicode `\w`, `\d`, `\b` (email, SSN, credit card, API key, IP) | **[outside tree]** These are Unicode in `regex` and ASCII in RE2. | **Port** where cheap: explicit Unicode classes plus a boundary check after each match. Otherwise **Narrow** for non-ASCII neighbours, as a listed divergence. |
| 5 | IGNORECASE folding (`K` U+212A, `ſ` U+017F) in crypto, IBAN, API key | **[outside tree]** The `regex` simple folding and Go `(?i)` folding may differ. Folded non-ASCII characters later fail base58 or IBAN `LETTERS`. | **Port** once the fixtures settle it. |
| 6 | Email validity through tldextract and the PSL | **[outside tree]** It depends on which Public Suffix List snapshot is used, and on how `extract` treats `local@` and IP hosts. | **Port** with one pinned PSL embedded in Go. First establish which PSL CI uses (section 9). |
| 7 | Equal-span, equal-score ties across types | The winner depends on the hash seed (sections 3.2 and 5.4). | **Port** with a fixed deterministic rule in Go, recorded as a divergence. Keep tie inputs out of the golden corpus. |
| 8 | `ipaddress` acceptance (leading-zero IPv4 octets, IPv6 zone ids) | **[outside tree]** It depends on the Python version. Go `net/netip.ParseAddr` has its own rules. | **Port** with explicit rules, after the golden run. |
| 9 | Offsets: code points versus bytes | Python offsets are in code points. Go strings are UTF-8 bytes. | **Port.** The golden findings record both kinds of offset. |
| 10 | Stdlib `re` `$` before a final `"\n"` in the whitespace merge | **[outside tree]** Go `$` matches only at the end of the text. | **Port.** Reproduce explicitly. |
| 11 | Regex timeout (60 s; the pattern is skipped and fails open) | RE2 runs in linear time, so there is no equivalent. | **Narrow.** Not ported; recorded as a divergence. |
| 12 | Crypto greedy match with no retry, and no `\b` | Python behaviour; it ports as is. | **Port.** |
| 13 | Wrapper JSON round trip (unchanged text, NaN, big ints, float repr, duplicate keys, lone surrogates) | **[outside tree]** Go `encoding/json` defaults differ on HTML escaping, map order, separators, NaN and lone surrogates. | **Port.** The collector uses `pyLoads` and `pyDumps` in `pyjson.go`; `golden_layers_test.go` checks `values` and `attributes`. |
| 14 | `_is_content_key` lowercasing | **[outside tree]** Python `"İ".lower()` gives two code points. Go `strings.ToLower` gives `"i"`. | **Port.** `keyLower` expands `İ` before lowercasing (`fi-collector/pkg/piiscrub/keys.go:149-158`). |
| 15 | spaCy E088 length limit, mapped to `UNSCANNABLE_VALUE` | **[outside tree]** It is spaCy-specific; the limit is `nlp.max_length`, 1,000,000 by default. | **Narrow.** Choose a Go limit separately, and document it. |

---

## 8. Corpus and expected file

The Python test `futureagi/tracer/tests/test_pii_golden_corpus.py` reads
`futureagi/tracer/tests/fixtures/pii_golden/`. The collector reads
`fi-collector/pkg/piiscrub/testdata/golden/`. The copy test
(`futureagi/tracer/tests/test_collector_golden_corpus_copy.py:12-24`) compares
both `inputs.json` and `expected.json` byte for byte.

### `inputs.json`

- **Header:** `presidio_version` must be `"2.2.362"`. The file also has a
  top-level `description`.
- **Layers:** three, each a non-empty list of objects with a kebab-case `id`.
  Ids are unique across all layers.
  - `strings`: `{"id", "text"}` plus an optional `note` that the test ignores.
    Plain texts. The Go port checks this layer in `golden_test.go`; it checks the
    `values` and `attributes` layers in `golden_layers_test.go`.
  - `values`: `{"id", "value"}`, also with an optional `note`. Passed to
    `scrub_pii_in_value(value, strict=True)`.
  - `attributes`: `{"id", "attributes"}`, also with an optional `note`. Passed to
    `scrub_span_attributes(attrs, strict=True)`.

### `expected.json`

Generated, never hand-written.

- **Header:** `presidio_version` and `spacy_model` (`"en_core_web_sm"`).
- **`strings` entries:**
  - `scrubbed`: the output of `scrub_pii_in_string(text, strict=True)`.
  - `findings`: from a second `analyze` call with the scrubber's own arguments.
    - Each finding has `entity_type`, code-point `start`/`end`, UTF-8
      `byte_start`/`byte_end`, `score` rounded to 4 places, and `recognizer`:
      the recognizer name, or null.
    - Findings are sorted by `(start, end, entity_type, recognizer)`.
- **`values` and `attributes` entries:** `scrubbed` only.

### Generation

1. **Missing file:** if `expected.json` does not exist,
   `test_presidio_golden_corpus_matches_expected` fails on purpose. It prints the
   canonical JSON between the lines `PII_GOLDEN_EXPECTED_BEGIN` and
   `PII_GOLDEN_EXPECTED_END`. That output is committed verbatim as `expected.json`.
   The print happens only if the two checks in step 4 pass.
2. **Formatting:** the canonical JSON is `json.dumps(..., indent=2,
   sort_keys=True, ensure_ascii=True)` plus a newline. It is ASCII-escaped so
   that NBSP, BOM, combining marks and look-alike letters in the corpus survive
   the copy out of the CI log. Per-line log timestamp prefixes are stripped
   when committing; nothing else is edited.
3. **Exceptions:** an input whose scrub (or analyzer call) raises is recorded as
   `{"raises": "<exception type>"}` in place of its result, so one input cannot
   stop the run and the exception type is pinned too.
4. **Checks before printing:** two checks run, in this order, before anything is
   printed. If the helper check or the tie guard fails first, nothing is printed;
   the named ids are fixed or removed and the run is repeated.
   - **Helper check:** the test fails and names the ids of any `strings` input
     where the test's `_findings` helper raised although the scrub returned text.
     That is a bug in the test, not in the scrubber.
   - **Tie guard:** it covers the `strings` layer only. The test fails and names
     the ids of any string whose findings hold two different entity types with
     the same `start`, `end` and rounded `score`. An exact tie can make the
     scrubbed text depend on hash order (`remove_duplicates` builds a set).
     The `values` and `attributes` layers are not checked for ties.
5. **Later runs:** the block is printed again when `expected.json` is malformed
   (not valid JSON) or differs from the scrubber's output. A malformed file gets
   only the print. A mismatch also reports the differing header keys, any
   unexpected top-level keys, and the differing ids, at most 50 per layer, with
   "(+N more)" for the rest. A change to `expected.json` is a behaviour change of
   the scrubber and is reviewed as one.
   - For example, `attr-structural-arguments-01` pins the scrubbed tool-call
     arguments as JSON text with default separators (`{"email": "<EMAIL_ADDRESS>"}`).
6. **Engine requirements:** the test never skips. It asserts that the engines
   initialise and that the installed presidio-analyzer and presidio-anonymizer are
   2.2.362.

### Gaps in the current test (not covered; follow-ups)

- It runs `strict=True` only. Non-strict behaviour is not pinned.
- Nothing generates the golden file under two `PYTHONHASHSEED` values. The tie
  guard refuses the known hash-order case; any other order dependence would show
  up only as a mismatch on a later run.
- There are no E088 inputs. Inputs over the spaCy length limit, if added, should
  be generated in code rather than committed.
- There is no registry assertion. The recognizer set, names, entities, context
  lists and `global_regex_flags` from section 2 are not pinned empirically.
- There is no PSL determinism probe for tldextract (item 6 in section 7).
- Findings record the recognizer name but not the pattern. The two IP patterns
  share the name `IPv6`, so a Go comparison cannot tell I2 from I3 except by score.
- `values` and `attributes` are not tie-checked; a future input there with an
  equal-span cross-type tie would only show up as a later mismatch.

### Out of scope

Neither `find_pii` nor `find_pii_basic` is part of the corpus or the Go port
(section 6). Only `find_pii` requests `PERSON` and `LOCATION`.

---

## 9. Not settled by the 2.2.362 tag source

The `expected.json` run, or Go-side checks, must decide these.

- **`regex` 2026.1.15:**
  - the flag values (IGNORECASE=2, MULTILINE=8, DOTALL=16);
  - that `\w`, `\d` and `\b` are Unicode by default on `str` patterns;
  - that IGNORECASE uses simple case folding (FULLCASE is not set);
  - how `[A-Z]` folds for `K` (U+212A) and `ſ` (U+017F).
- **tldextract 5.3.1:**
  - how `extract()` treats the `local@` prefix;
  - what `fqdn` is for IP-literal hosts and unknown suffixes;
  - whether the default extractor fetches the live Public Suffix List or uses its
    bundled snapshot. This is a determinism risk for the golden file. Open
    question: which PSL does CI use?
- **Python version in CI:** `ipaddress` handling of leading-zero IPv4 octets and of
  IPv6 scope ids (`%eth0`); str hash randomization (`PYTHONHASHSEED`).
- **phonenumbers 9.0.26:**
  - that leniency 1 is VALID;
  - what the "UK" and "FE" region passes find;
  - what VALID rejects (for example invalid area codes and adjacent letters).
- **spaCy 3.8.13 / en_core_web_sm 3.8.0:**
  - the E088 condition (`len(text) > nlp.max_length`) and whether it counts code points;
  - that the label set has no `PHONE`;
  - lemmas, and stopword and punctuation flags;
  - whether whitespace tokens become keywords and use up window slots.
- **Stdlib:** `re` `$` before a final newline; the `json.loads` and `json.dumps`
  defaults; `str.lower()` on `İ`.
- **Go:**
  - that RE2 `\w`, `\d` and `\b` are ASCII-only;
  - leftmost-first matching (without `Longest()`);
  - `(?i)` folding;
  - `net/netip` parsing rules.

### Traced predictions (unconfirmed; the fixtures decide)

- **`2001:db8::1`:** I2 alternative 2 matches `2001:db8::`, so the output is
  `<IP_ADDRESS>1`.
  - `dead::beef` likewise matches `dead::`, giving `<IP_ADDRESS>beef`.
  - `fe80::1%eth0`: alternative 2 matches `fe80::` before the `fe80...%`
    alternative is tried.
- **`::1` at the start of the text or after a space:** the leading `\b` blocks I2,
  so only I3 `::` matches at 0.1, giving `<IP_ADDRESS>1`.
- **`std::vector` and `Foo::Bar`:** I2 alternative 9 matches `::` at 0.6, which
  replaces the I3 duplicate.
- **`64:ff9b::192.0.2.33`:** I2 matches `64:ff9b::` and I1 matches `192.0.2.33`.
  The spans touch, so they stay two tokens: `<IP_ADDRESS><IP_ADDRESS>`.
- **A Bitcoin address followed by alphanumerics** (or preceded by `1` or `3` plus
  alphanumerics): while the pattern's tail has room, the greedy match becomes
  longer, fails the checksum, and the address is missed (`crypto-greedy-01`). An
  address already at the tail cap is not extended.
- **A valid lowercase IBAN:** kept at 0.5 on the None path, and still redacted.

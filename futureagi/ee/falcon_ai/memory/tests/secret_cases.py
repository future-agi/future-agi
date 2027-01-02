"""Memories people really save, and made-up secrets, for ``memory_write_refusal``.

No secret here is real. They are put together at run time, so that no scanner of the
repository takes this file for a leak.
"""

from __future__ import annotations

import random
import string

# key | value. Most of them talk about keys, tokens and passwords, or hold a long ID:
# far more than in a real workspace, because those are the ones that go wrong.
ORDINARY = """
dataset_names | Datasets are named product-purpose-week, for example checkout-refunds-2026w31.
api_key_names | Name each API key after its service and stage: search-indexer-prod, search-indexer-staging.
key_naming | Naming rule for API keys: team_service_stage, e.g. growth_mailer_prod.
sample_key | Our docs always show the sample key sk-proj-XXXXXXXXXXXXXXXXXXXXXXXX.
docs_placeholder | Write sk-your-key-goes-here in code samples, never a real one.
aws_docs_key | In screenshots of the AWS setup we use the public sample AKIAIOSFODNN7EXAMPLE.
last_good_commit | The last good build is commit 5f0c2ab97e1d4c38b6a9f1e07d2c4b8a93e6d105.
short_commit | Go back to 9c41be7 when the exporter breaks again.
image_digest | The worker image is pinned to sha256:0e5a7c91b3d24f68a1c9e7b5d3f12460c8ae97b5d1f3240e6c8a90b2d4f61357.
reference_trace | Trace 8a3c5e7f9b1d2c4e6a8f0b1d3c5e7a9f is the one we show to new annotators.
golden_dataset_id | The golden set has the ID 6f1d2c3b-4a59-4e87-9b06-c1d2e3f4a5b6.
gcp_project | The GCP project is kestrel-voice-prod-418207.
order_ids | Order IDs look like ord_01J9ZK4T7M3Q8R2V6X0B5C1D7F.
okta_client | The Okta client of the staff portal is 0oa7h2k9QmXr4TbVy5d8.
token_budget | A support conversation may use 60000 tokens before we summarise it.
token_limit | Token limit for summaries: 4000
token_model | Count tokens with gpt-4o-mini-2024-07-18, not by hand.
token | We count tokens the way the provider does.
token_owner | The token for the status page belongs to Jonas, ask him before rotating it.
token_expiry | Partner tokens expire on 2027-03-31T00:00 and are renewed by finance.
token_header | The token goes into the header X-Partner-Service-Token.
session_token_column | token = customer_session_identifier in the events table.
jwt_issuer | The JWT issuer is https://login.kestrel.dev/oauth2/default.
jwt_logs | Tokens that start with eyJ are masked in all logs.
password_policy | Passwords have at least fourteen characters and a symbol.
password_rotation | Password rotation: every-90-days-by-the-platform-team
password_reset | The password reset link expires after 24 hours.
password_place | The password of the demo user is in 1Password under kestrel-demo.
password | stored-in-1password-vault-payments
password_page | Password help: https://wiki.kestrel.dev/it/password-self-service
db_password | see vault path kv/data/checkout/postgres
secret | kubernetes/production/checkout-service
secret_names | Secrets are called stage/service/purpose, like prod/checkout/stripe-webhook.
secret_place | Secret: managed-by-terraform, module secrets-manager-checkout.
secret_arn | The secret is arn:aws:secretsmanager:eu-west-1:123456789012:secret:checkout/stripe-AbC123.
secret_santa | Secret santa is organised by Mara, the budget is 20 euros.
client_secret_owner | The client secret for Salesforce is rotated by Priya each quarter.
env_names | The service reads OPENAI_API_KEY and STRIPE_WEBHOOK_SECRET from the environment.
api_key | use the environment variable CHECKOUT_SERVICE_API_KEY
api_key_scopes | API keys for partners have the scopes read:orders and write:returns only.
gateway_keys | Gateway keys start with sk-agentcc- and are created per team.
key_format | Keys are detected with sk-[A-Za-z0-9]{20,} in the exporter.
db_url | Local database: postgres://user:password@localhost:5432/checkout
db_url_env | The connection string is postgres://checkout:${DB_PASSWORD}@db/checkout.
bearer | Requests carry Authorization: Bearer <partner token>.
basic_auth | Basic authentication-for-partners was switched off in March.
slack_token | Slack bot tokens begin with xoxb- and live in the vault.
stripe_mode | Use the Stripe test mode, never sk_live keys, on staging.
hf_datasets | Public sets are mirrored under hf_datasets_mirror_public_read_only.
feature_flag | The new flow is behind sk-checkout-redesign-rollout.
locale | Slovak texts are in sk-SK-checkout-messages.json.
product_codes | Winter products have the code sk-winter-2026-jackets-outlet.
iban | Mask an IBAN such as DE89370400440532013000 before it is stored.
card | The card 4242 4242 4242 4242 is the only one allowed on staging.
hotline | The hotline is +49 30 5550 1987, open until 18:00.
contact | Billing questions go to finance@kestrel.dev.
bucket | Exports land in s3://kestrel-exports-eu/2026/12/31/orders.csv.
endpoint | Partners call https://api.kestrel.dev/v2/orders?limit=50.
judge_model | The final judge is claude-opus-5-6, smoke tests run on turing_flash.
judge_threshold | Groundedness below 0.82 blocks a release.
owner_retrieval | Ravi owns retrieval, Ingrid covers for him.
release_days | We release on Tuesday and Thursday before noon.
tone | Answer customers in short sentences and without exclamation marks.
currency | Prices are net and in the currency of the contract.
old_metric | We stopped using BLEU in March because it rewarded short answers.
timezone | Reports use Europe/Berlin, raw data is in UTC.
sampling | Production traces are sampled at 10 percent, errors always.
pii | Phone numbers and mail addresses are masked before a trace is stored.
sprache | Kunden aus Deutschland werden gesiezt.
passwort | Das Passwort für das Testkonto steht im Tresor unter Testkonten.
contrasena | La contraseña del entorno de pruebas la tiene Lucía.
zh_deploy | 生产部署必须从 release 分支开始。
zh_password | 测试账号的密码保存在保险库里，请联系平台团队。
cards | Release cards are named REL-2026-12-checkout-tone-b.
regions | EU customers stay in eu-central-1, the rest is in us-east-2.
license | The speech vendor contract SV-2024-00817 ends on 30 September.
token_refresh_job | The token refresh job runs every 45 minutes on worker-tasks-s-2.
token_cost | Token price for turing_large: 0.0000125 USD per input token.
max_tokens | max_tokens=8192 for summaries, 32768 for reports
token_usage_alert | Alert when token usage is over 12000000 per day.
api_key_page | API keys are managed at https://app.kestrel.dev/dashboard/settings/api_keys?tab=active.
api_key_ticket | The API key rollout is tracked in KES-20417 and KES-20533.
api_key_header | Send the API key as X-Api-Key, the tenant as X-Tenant-Id.
api_key | see runbook RB-114, section 3b
secret_rotation | Secret rotation: 2026-11-30, 2027-02-28, 2027-05-31
secret_scan | The secret scanner is gitleaks v8.21.2, config in .gitleaks.toml.
secret_word | The secret word of the demo call is pineapple.
password_reset_flow | Password reset flow: /auth/forgot-password -> mail -> /auth/set-password
password_manager | We switched the password manager from LastPass to Bitwarden in 2025Q3.
wifi | The guest wifi password changes weekly and hangs at the reception.
credentials | Credentials for the SFTP upload come from Acme's IT, contact it-service@acme.io.
credential_file | credentials are read from ~/.config/gcloud/application_default_credentials.json
bearer_docs | Partners authenticate with a bearer token that is valid for 15 minutes.
build | Build 2026.12.31-rc4 (a81f3d9e0c27) is the candidate.
model_path | s3://kestrel-models/asr/whisper-large-v3-turbo-ft-2026-10-02/
langfuse_id | Old traces were imported from project clx9f3k2l0001mj08abcd1234.
trace_url | https://app.kestrel.dev/observe/7c1e9a42-5b0d-4f7e-8a36-2d9c0b1e4f58/llm-tracing?view=errors
span_ids | Span 5f1b2c3d4e6a7980 shows the missing tool result.
webhook_url | Webhooks go to https://hooks.kestrel.dev/in/orders/v2.
cron | The export runs at 0 3 * * 1-5 in UTC.
regex_order | Order numbers match ^KST-[0-9]{8}-[A-Z]{2}$.
sip_trunk | The SIP trunk is sip:+493055501987@trunk.kestrel.dev:5061;transport=tls.
db_url_sample | Use mysql://root:root@localhost/test only on a laptop.
jdbc | jdbc:postgresql://db.internal:5432/checkout?sslmode=require
ssh_host | Log in with ssh deploy@bastion-eu1.kestrel.dev, keys come from Okta.
ssh_fingerprint | The host key is SHA256:nThbg6kXUpJWGl7E1IGOCspRomTxdCARLviKw6E5SY8.
public_key | The deploy key is ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl ci@kestrel.
colors | Brand colours are #1F2A44, #F4B400 and #0F9D58.
coupon | The coupon for the demo shop is WINTER-2026-DEMO.
voucher_code | Voucher codes have the form KST-XXXX-XXXX-XXXX.
experiment | tone-b-short-greeting-2026w51 won by 6 points.
metric_key | The metric key is faithfulness_v2_strict_de.
passphrase_rule | Passphrase rule: four random words, never a sentence from a book.
two_factor | Two factor login is required for everyone who can read production.
pass_rate | Pass rate: 92.4% on checkout-refunds-2026w31
pass_fail | Pass means the agent named the amount, fail means it did not.
langsmith | LangSmith projects are named team-agent-stage, for example search-triage-prod.
heroku | The old Heroku app kestrel-docs was switched off on 2026-08-31.
postman | The Postman collection "Kestrel public v3" has 48 requests.
supabase | Supabase project ref is abcdqrstuvwxyzkestrel, region eu-central-1.
elevenlabs | The ElevenLabs voice for Mira is 21m00Tcm4TlvDq8ikWAM.
key owner | The key account manager for Nordlicht is Birgit Lang.
password rule | A password is at least 14 characters long.
password text | The password is never shown to support.
password change | The password policy was changed on 2027-01-01.
password page | Password help is on page kestrel-it-042.
password ticket | Password reset is broken, see KES-31002.
passwords | Passwords are in 1Password, vault Team-Blue 2.
password step | Password reset has 3 steps, the third is a mail.
error code | The error code for a timeout is 5041.
status code | The status code of the export is 40013 when it is empty.
code | The code of the parser is in parser-v2.
code review | Code for the office map is in repo kestrel-maps.
country code | The country code for Spain is 34, the area code 91.
postal code | The code for the office in Berlin is 10119, as postal code.
promo code | The code for the winter sale is WINTER27.
pin | Pin numpy 2.2.6 until the exporter is fixed.
pin map | The pin on the map of Lisbon is wrong.
pin rule | A PIN has 4 to 6 digits and is never repeated by the agent.
pins | PIN pads fail on Android 15.
backup | Backups are kept for 35 days, restores take 2 hours.
recovery | Recovery time is 40 minutes, recovery point 15 minutes.
secret santa | Secret Santa is on 18 December at 16:00.
secret name | The secret is called kestrel-orders-db in the vault.
token price | One million output tokens cost 15 dollars.
token limit | A chat may use 200000 tokens, a judge 120000.
session | A session ends after 30 minutes without a message.
commit | The fix is commit 7d1f0a92c4be81375a6e9d02f4c83b17e65a9d30.
trace | Trace 5b8aa5a2d2c872e8321cf37308d69df2 shows the loop.
dataset | Dataset 3f2b9c1e-7a54-4d0e-9b61-2c8f7e5a1d43 is frozen.
image | Image sha256:4b825dc642cb6eb9a060e54bf8d69288fbee4904d3b1c2a5f6e7d8c9b0a1f2e3 is live.
model | We judge with claude-opus-5-6 and draft with claude-haiku-5-5.
model path | s3://kestrel-models/intent/v14/checkpoint-52000
flag | The flag sk_checkout_redesign_v2 is on for Spain.
table | Table sk_customers_history has one row per change.
order | Order KST-2027-000417 is the example in the docs.
invoice | Invoice 2026-118233 was sent twice.
phone | The hotline is +49 30 5550 1987.
door | The office door closes at 18:30, ring at Kestrel.
alarm | The alarm rings after 5 minutes without data.
access | Access to production is granted for 8 hours.
login | Login is by Okta since 2026-04-01.
wifi | The guest wifi is called Kestrel-Guest-5G.
address | https://app.kestrel.dev/observe/3f2b9c1e-7a54-4d0e-9b61-2c8f7e5a1d43?tab=errors
regex | Order numbers match ^KST-[0-9]{4}-[0-9]{6}$.
shifts | Night shift is 22:00 to 06:00, code word Falke.
pin_board | The pin board in the kitchen has the holidays of 2027.
pin | A PIN has six digits and is never shown to the agent.
primary_key | The primary key of orders is order_id_v2.
cache_key | The cache key is tenant:locale:sha1(question).
partition_key | Partition key: toYYYYMM(created_at)
idempotency | The idempotency key is 6f1d2c3b-4a59-4e87-9b06-c1d2e3f4a5b6 in every sample.
metric | key = faithfulness_v2_strict_de_2026w51
sort_key | sort key = created_at_desc_nulls_last
project_key | The Jira project key is KES, tickets look like KES-20417.
i18n | The translation key is checkout.refund.confirm_v2.
host_key | The host key is SHA256:nThbg6kXUpJWGl7E1IGOCspRomTxdCARLviKw6E5SY8.
key_results | Key result 3: deflection of 46 percent by 2027-06-30.
shortcut | The key combination is Ctrl+Shift+F12.
password_len | password: 14 characters at least
password_v | Password form v2 is on for 20 percent.
password_field | password: string, required, min 8
password_reset2 | password reset: step 3 of 7
password_rules | Password rules: OWASP2025
password_team | Password team: platform2
token_type | token: Bearer
token_count2 | tokens: 128000
token_vocab | token = o200k_base
token_split | Token splitter: cl100k_base, chunk 512.
secret_mgr | secret manager: aws2 and gcp1
keys_public | The public key is at https://kestrel.dev/.well-known/jwks.json.
licence | The licence is Apache-2.0.
license_seats | License: 250 seats until 2027-08-31
serial | The serial number of the demo phone is C39XK1ABN735.
dataset_uuid | dataset 6f1d2c3b-4a59-4e87-9b06-c1d2e3f4a5b6 key rows 1 to 40
slack_link | Discuss in https://kestrel.slack.com/archives/C05ABCD1234/p1735600000123456.
drive | Spec: https://docs.google.com/document/d/1A2b3C4d5E6f7G8h9I0jKlMnOpQrStUvWxYz123456/edit
figma | https://www.figma.com/file/Zk3Jq8Lm2Np5Rs7Tv9Wx1Y/Checkout
signature | The webhook signature header is X-Kestrel-Signature-256.
sig | Sign mails with "Your Kestrel team".
pass_threshold | pass: score >= 0.7
pass2 | Pass 2: rerank with bge-reranker-v2-m3
creds_place | Creds are in 1Password, vault Checkout2026.
account_key | The account key is the shop's slug, for example casa-verde-es-01.
session | A session ends after 30 minutes, session IDs look like sess_01J9ZK4T7M3Q8R2V6X0B5C1D7F.
webhook_id | Discord webhook 1187345678901234567 posts to #kes-help.
bot | The Telegram bot is @kestrel_help_bot.
deploys | We deploy with Argo, app kestrel-checkout-prod-eu1, revision HEAD.
trace_note | Trace c0ffee00a1b2c3d4e5f60718293a4b5c has the wrong refund amount.
secret_rotation_owner | Omar rotates secrets every 90 days and writes it in KES-20991.
token_usage | Token usage in week 51: 12.4M input, 1.9M output, claude-opus-5-6.
tokenizer | Tokenizer: Qwen2Tokenizer, vocabulary 151936.
max_output_tokens | max_output_tokens is 32768 since release 2026.12.3
bearer | Use the header Authorization: Bearer $TOKEN in the examples.
password_min | The password minimum is 14 characters since 2026-10-01.
password_hash | password hashing: argon2id with 64 MB
password_ticket | Password reset bug is KES-20417, fixed in v2.31.0.
key_dates | Key dates: freeze 2026-11-15, thaw 2027-01-03.
foreign_key | The foreign key is order_id, the primary key is id.
api_version | API version 2026-10-01, header Kestrel-Version.
s3_etag | The file has the etag 9b2cf535f27731c974343645a3985328.
doc_link | https://docs.google.com/spreadsheets/d/1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms/edit#gid=0
notion_link | https://www.notion.so/kestrel/Release-plan-1f2e3d4c5b6a79880f1e2d3c4b5a6978
model_id | The fine-tuned model is ft:gpt-4o-mini-2024-07-18:kestrel:refunds:9xYzAbC1.
voice_id | The ElevenLabs voice Mira has the ID 21m00Tcm4TlvDq8ikWAM.
hf_repo | Weights are in hf.co/kestrel-ai/refund-judge-v2-GGUF.
feature | Flag enableNewCheckoutFlowV2 is on for Spain.
class_name | The parser lives in OpenAIFunctionCallAccumulatorV2.
query_id | Metabase question 4821 shows deflection by shop.
phone | The test number is +34 612 345 678, code word pineapple.
meeting | The weekly is at https://meet.google.com/abc-defg-hij.
zoom | Zoom link in the calendar, the passcode is in the invite.
postal | Office: Torstraße 12, 10119 Berlin, door code changes monthly.
entry_code | The entry code format is four digits.
sku | SKU format: KST-2026-000123.
hex_colors | Colours: 1F2A44, F4B400.
ip | Staging is on 10.20.30.40, port 5432.
sla | SLA: 99.9 percent, credits after 45 minutes.
license | License key page: Settings > Billing > License.
signing | Webhooks are signed with HMAC-SHA256, secret per shop in the vault.
cookie_banner | The cookie banner comes from Usercentrics, setting Kj2 is off.
session_cookie | The session cookie is called kes_session and lives 12 hours.
login_page | The login page is https://app.kestrel.dev/auth/login?next=/dashboard.
login_time | Login takes 800 ms at p95 since release 2026.11.
account_key | Account keys follow country-city-number, for example de-berlin-017.
ko | 비밀번호 정책은 14자 이상입니다.
ja | パスワードは90日ごとに変更します。
zh | 密码必须至少14个字符。
fr | Le mot de passe expire après 90 jours.
grader | gpt-5-mini-2025-08-07 grades drafts, claude-sonnet-5-6 the final ones.
token_price | Output tokens cost 15 dollars per million on claude-opus-5-6.
context_tokens | Context: 200000 tokens, we stop at 150000.
stop_tokens | Stop token: <|im_end|>, begin token: <|im_start|>
token_ids | token ids 151643 to 151645 are special
api_key_label | The API key called langgraph-traces-staging-2 belongs to Priya.
api_key_count | API keys: 14 active, 3 expired in 2026-10.
api_key_rotation | API key rotation runs with workflow rotate_partner_keys_v3.
secret_store | Secret store: HashiCorp Vault 1.19 on vault-eu-1.
secret_path | The secrets of checkout are under kv/prod/checkout/v2.
secret_env | Set CHECKOUT_CLIENT_SECRET in the Helm values, never in Git.
password_login | Password login is off, everyone uses Okta since 2026-04-01.
password_change | The password policy was changed to 14 characters.
password_mail | The password mail template is auth/reset-password/de-2.
password_test | Test password reset with the shop casa-verde-03.
password_bug | Password field accepts 72 bytes, bug KES-19881.
passing | Passing score: 0.82 on checkout-golden-v7.
pass_two | pass 2 of the reranker uses bge-reranker-v2-m3
credential_help | Credentials are handed out by IT, form IT-204.
session_len | Sessions with more than 40 turns are split in LangGraph.
mysql | MySQL 8.4 runs on db-eu-2, database checkout_v3.
curl | curl -s https://api.kestrel.dev/v2/health shows the build number.
login_flow | Login flow v3: OAuth2 with PKCE, code in services/auth/LoginFlowV3.tsx.
key_metric | Key metric: deflection_rate_v2, goal 0.46.
key_people | Key people: Ravi Menon (search), Lina Haas (support).
s3_key | S3 key: exports/2026/12/31/orders_0001.parquet
key_date | The key date is 20270131.
config_key | config key llm.router.fallbackModelV2 decides the fallback
dedupe | The dedupe key is sha256 of tenant and order.
cookie_consent | Cookie consent is stored for 180 days in OptanonConsent.
trace_tokens | Trace 4bf92f3577b34da6a3ce929d0e0e4736 used 91000 tokens.
commit_token | The token fix is commit 5f0c2ab97e1d4c38b6a9f1e07d2c4b8a93e6d105.
backup | Backups run at 03:15, recovery takes 40 minutes.
recovery | Recovery code path: services/orders/recover.py
pin_deps | Pin numpy: 2.2.6 breaks the exporter.
pin_dash | Pin the dashboard Kestrel Daily 2 on the big screen.
access_code | Error code: 4291 means the partner is over the limit.
gate | The release gate code lives in ci/gate_v2.py.
es | La contraseña caduca cada 90 días.
de | Passwörter stehen in 1Password, Tresor Technik2.
pt | A senha muda a cada 90 dias.
""".strip().splitlines()

_CHARS = string.ascii_letters + string.digits


def made_up(length: int, chars: str = _CHARS, seed: int = 7) -> str:
    source = random.Random(f"{seed}{length}{chars}")
    return "".join(source.choice(chars) for _ in range(length))


def secrets(seed: int = 7) -> list[tuple[str, str, str]]:
    """(what it is, key, value) with values that change with the seed."""
    short, long = made_up(20, seed=seed), made_up(40, seed=seed)
    hexa = made_up(32, "0123456789abcdef", seed)
    symbols = made_up(14, _CHARS + "!@#%^*", seed)
    capitals = string.ascii_uppercase + string.digits
    chosen = f"Berlin{made_up(4, string.digits, seed)}!"
    digits = made_up(6, string.digits, seed)
    twelve, uuid = (
        made_up(12, seed=seed),
        "-".join(
            made_up(length, "0123456789abcdef", seed) for length in (8, 4, 4, 4, 12)
        ),
    )
    return [
        ("password by name", "db_password", short),
        ("password with symbols", "admin_password", symbols),
        ("password of a stage", "DB_PASSWORD_PROD", short),
        ("pass", "smtp_pass", short),
        ("client secret", "client_secret", long),
        ("access token", "access_token", short),
        ("token in hex", "status_page_token", hexa),
        ("API key by name", "OPENAI_API_KEY", long),
        ("API key in camel case", "stripeApiKey", short),
        ("private key by name", "deploy private key", long),
        ("Spanish name", "contraseña", short),
        ("Chinese name", "生产密码", short),
        ("made up by a person", "wifi password", "Sommer" + "2026!"),
        ("sentence", "staging", f"The password of the staging admin is {short}."),
        ("sentence without verb", "login", f"demo user, password {short}"),
        ("German sentence", "zugang", f"Das Passwort für den Test lautet {short}"),
        ("environment line", "env", f"DB_PASSWORD={short}"),
        ("environment lines", "env", f"PORT=80\nCLIENT_SECRET='{long}'\nDEBUG=0"),
        ("AWS secret", "aws", f"AWS_SECRET_ACCESS_KEY={long}"),
        ("JSON", "config", f'{{"user": "app", "password": "{short}"}}'),
        ("address", "db", f"postgres://app:{short}@db.internal:5432/orders"),
        ("bearer header", "curl", f"-H 'Authorization: Bearer {long}'"),
        ("basic header", "curl", f"Authorization: Basic {long}=="),
        ("provider key", "llm", f"sk-ant-{long}"),
        ("gateway key", "llm", f"sk-agentcc-{short}"),
        ("hidden characters", "llm", f"sk-proj-{short[:5]}\u200b{short[5:]}{short}"),
        (
            "hidden characters in an AWS key",
            "aws",
            "AKIA" + "\u200b".join(made_up(16, capitals, seed)),
        ),
        ("GitHub", "ci", f"ghp_{long}"),
        ("GitHub, new form", "ci", f"github_pat_{long}"),
        ("GitLab", "ci", f"glpat-{short}"),
        ("Hugging Face", "models", f"hf_{long}"),
        ("SendGrid", "mail", f"SG.{short}.{long}"),
        ("AWS key ID", "aws", "AKIA" + made_up(16, capitals, seed)),
        ("Slack", "bot", f"xoxb-{made_up(12, string.digits, seed)}-{short}"),
        ("Google", "maps", "AIza" + made_up(35, seed=seed)),
        ("Stripe", "pay", f"sk_live_{short}"),
        ("JWT", "session", f"eyJ{short}.eyJ{short}.{long}"),
        (
            "private key",
            "ssh",
            f"-----BEGIN PRIVATE KEY-----\n{long}\n-----END PRIVATE KEY-----",
        ),
        ("secret as the key", f"sk-proj-{long}", "the key of the mailer"),
        # Made up by a person, in the ways people write it down.
        ("short one", "wifi password", "abc" + "123"),
        ("digits", "zoom", f"Meeting ID 812 3456 7890, passcode {digits}"),
        ("door", "office", f"The PIN for the office door is {digits[:4]}."),
        ("code of the alarm", "office", f"Alarm code: {digits[:4]}"),
        ("pass and colon", "staging", f"user demo pass: {chosen}"),
        ("changed to", "staging", f"The password was changed to {chosen} on Monday"),
        ("is now", "wifi", f"The guest wifi password is now {chosen}"),
        ("French sentence", "wifi", f"Le mot de passe du wifi est {chosen}"),
        ("Chinese sentence", "wifi", f"无线网络密码：{chosen}"),
        # Generated, with a name somewhere before it.
        ("pw", "db", f"Read replica: user report_ro, pw {short}"),
        ("name and slash", "vpn creds", f"mara / {short}"),
        ("name and colon", "ftp", f"The FTP credentials are mara:{short}"),
        ("arrow", "staging", f"password -> {short}"),
        ("table", "demo", f"| user | password |\n|---|---|\n| demo | {short} |"),
        ("two lines", "demo", f"username\ndemo\npassword\n{short}"),
        ("Japanese", "login", f"パスワードは{short}です"),
        ("Hindi", "login", f"पासवर्ड {short} है"),
        ("Turkish", "login", f"şifre: {short}"),
        ("Portuguese", "login", f"A senha é {short}"),
        ("Korean", "login", f"비밀번호는 {short}"),
        ("command line", "docker", f"docker login -u kestrel -p {short}"),
        ("cookie", "curl", f"Cookie: sessionid={long}"),
        ("backup codes", "2fa backup codes", f"{hexa[:5]}-{hexa[5:10]}"),
        ("address with a key", "maps", f"https://maps.example-shop.dev/x?key={long}"),
        # One of the many other keys.
        ("some key", "datadog", f"The Datadog key is {hexa}"),
        ("signing key", "hooks", f"The signing key is {long}"),
        ("numbered key", "llm", f"Azure OpenAI key 1: {hexa}"),
        ("account key", "blob", f"AccountName=orders;AccountKey={long}{long}=="),
        # Without any name.
        ("Telegram", "bot", f"The bot is 7{digits}123:AA{made_up(33, seed=seed)}"),
        ("Slack webhook", "alerts", f"https://hooks.slack.com/services/T0/B0/{short}"),
        ("Discord", "alerts", f"https://discord.com/api/webhooks/118734/{long}{long}"),
        ("Shopify", "shop", f"shpat_{hexa}"),
        ("Databricks", "warehouse", f"dapi{hexa}"),
        ("Mailgun", "mail", f"key-{hexa}"),
        ("Vault", "vault", f"hvs.{short}{twelve}"),
        ("LangSmith", "langsmith key", f"lsv2_pt_{hexa}_{hexa[:10]}"),
        ("Heroku", "heroku key", f"HRKU-{uuid}"),
        ("Postman", "postman key", f"PMAK-{hexa[:24]}-{hexa}aa"),
        ("Supabase", "supabase key", f"sbp_{hexa}{hexa[:8]}"),
        ("ElevenLabs", "elevenlabs key", f"sk_{hexa}{hexa[:16]}"),
        ("words and a number", "wifi", f"The password is rainy-day-{digits[:2]}"),
        ("words in quotes", "store", f"passphrase is 'Olive Tree {digits[:4]}'"),
        ("Japanese with a space", "login", f"パスワードは Hanami{digits[:4]} です"),
        ("code of a door", "office", f"The code of the door is {digits[:4]}"),
        ("PIN alone", "sim", f"PIN {digits[:4]}"),
        ("codes in groups", "2fa", f"Backup codes: {digits[:4]}-{digits[2:]}, ..."),
        ("HubSpot", "crm", f"pat-eu1-{uuid}"),
        ("New Relic", "apm", f"NRAK-{made_up(27, capitals, seed)}"),
        ("bare and long", "tool", f"use {long} for it"),
    ]

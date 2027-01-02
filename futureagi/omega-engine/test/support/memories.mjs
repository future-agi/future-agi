// Made-up memories of one workspace, in the "key: value" form the host sends, and questions in
// other words than the memory that answers them. The key each one needs was marked by hand.
export const MEMORIES = `
primary_judge_model: Use turing_large for every quality evaluation unless somebody says otherwise
support_bot_owner: Priya Raman maintains the customer support agent and approves its prompt changes
refund_policy_threshold: Agents may promise money back up to 200 dollars without a supervisor
prod_project_name: The live traffic of the shopping assistant lands in project checkout-assistant-prod
staging_project_name: Pre-release traffic goes to checkout-assistant-stg
weekly_report_day: Send the quality summary every Monday morning before standup
latency_target: The voice agent must answer within 1.2 seconds at the 95th percentile
preferred_currency: Show spend in euros, not dollars
hallucination_threshold: A groundedness score under 0.7 counts as a failure
dataset_golden_faq: The golden FAQ set has 412 rows and lives in dataset faq-golden-v3
incident_channel: Post outages to the Slack channel #agent-oncall
timezone: The team works in Asia/Kolkata, show times in IST
retrieval_chunking: Documents are split into 800 token pieces with 100 token overlap
vector_store: Knowledge articles are indexed in Weaviate, collection help_articles
escalation_rule: Hand over to a human after two failed attempts to understand the caller
banned_topics: The bot must refuse medical dosing questions and legal advice
summary_style: Prefers short bullet lists over paragraphs
prompt_version_live: Prompt support-main version 14 is what customers see today
prompt_version_candidate: Version 17 of support-main is being trialled on 10 percent of chats
experiment_naming: Name experiments with the date first, then the team, then the change
annotation_team: Three contractors in Manila label 200 conversations a day
annotation_guideline: Label tone as rude only if the agent insults or mocks the customer
sso_provider: Staff log in through Okta
data_retention: Traces older than 90 days are deleted for GDPR reasons
pii_rule: Mask phone numbers and card numbers before anything is stored
api_rate_limit: Our OpenAI account allows 10000 requests per minute
fallback_model: When Claude is down the gateway switches to gpt-4o-mini
budget_monthly: Do not spend more than 3000 dollars a month on judges
simulate_personas: Test calls use the angry traveller, the confused senior and the fast talker
flight_agent_goal: The airline agent should rebook a cancelled flight in under six turns
error_cluster_known: The ToolTimeout cluster in checkout is caused by the slow inventory service
inventory_service_owner: Marco from logistics looks after the stock lookup endpoint
release_freeze: No deployments between 20 December and 3 January
language_support: The assistant answers in English, Hindi and Spanish
hindi_quality: Hindi replies are often too formal, reviewers mark them down
eval_schedule: Regression evals run each night at 02:00
ab_test_result: Shorter greetings raised completion by 6 points in October
customer_vip: Northwind Bank is the biggest account and must never see experimental prompts
contract_renewal: The Northwind agreement is up for renewal on 15 March
trace_sampling: Only 25 percent of production spans are kept
alert_threshold_errors: Page someone when the error rate passes 3 percent for ten minutes
tool_naming: Internal tools start with the prefix acme_
sql_dialect: Analytics questions run against ClickHouse, not Postgres
dashboard_link_owner: Lena built the executive dashboard and updates it on Fridays
json_output_rule: Extraction prompts must return strict JSON without markdown fences
temperature_setting: Judges run at temperature 0, writers at 0.7
context_window_issue: Long insurance PDFs overflow the prompt, so only sections 2 and 5 are sent
insurance_agent: The claims assistant reads policy documents and drafts a decision letter
claims_accuracy: Claims decisions matched the adjusters in 88 percent of cases in the last audit
audit_date: The external audit happens every June
voice_provider: Calls are placed through Vapi with an ElevenLabs voice
voice_name: The caller hears the voice called Rachel
interruptions_metric: Count barge-ins per call, more than three is bad
transcription_vendor: Speech is turned into text by Deepgram nova-3
kb_refresh: Help articles are synced from Zendesk every six hours
ticket_system: Bugs go to Linear, team AGENT
code_repo: Agent code is in the monorepo under services/assistant
deploy_tool: Releases go out through ArgoCD
feature_flag_tool: LaunchDarkly controls who gets the new planner
planner_agent: The new planner breaks a request into at most four subtasks
subtask_failure: When a subtask fails twice the planner gives up and apologises
cost_per_chat: An average support chat costs 4 cents
cost_outlier: Chats with more than 30 turns are usually loops, not real customers
loop_detection: Flag a conversation when the same tool is called five times with equal input
csat_source: Satisfaction scores come from the survey after each chat
csat_target: Aim for 4.5 stars on average
nps_owner: Growth team tracks promoter score, not us
greeting_text: The bot introduces itself as Mira
brand_tone: Friendly, never uses exclamation marks
competitor_mentions: Do not compare us with rivals by name
discount_rule: Only offer the 10 percent coupon to people who say they are leaving
cancel_flow: Subscriptions can be ended in chat after confirming the email address
identity_check: Ask for the order number and postcode before sharing account details
fraud_signal: Three address changes in one day should be sent to the risk desk
risk_desk_contact: risk desk is reachable at extension 4410
warehouse_locations: Parcels ship from Leipzig and Poznan
shipping_delay: Poland deliveries are two days late since the strike
return_window: Customers can send items back within 30 days
gift_cards: Gift cards are never refundable
tax_rule: Prices shown in Germany include 19 percent VAT
holiday_hours: Human agents are offline on public holidays
night_shift: From 22:00 to 06:00 only the bot answers
queue_wait: Average wait for a person is seven minutes at noon
eval_toxicity: Use the built-in toxicity check on every outgoing message
eval_custom_politeness: The politeness check is a custom template with a 1 to 5 scale
eval_flaky: The completeness eval disagrees with itself on long answers
eval_disabled: Conciseness scoring is switched off because sales disliked it
ground_truth_source: Correct answers were written by the support leads in August
training_data_ban: Do not use customer chats for fine tuning
fine_tune_job: The intent classifier was tuned on 12000 synthetic messages
intent_list: There are 27 intents, the newest one is loyalty_points
loyalty_program: Points expire after 18 months
mobile_app: The chat widget also runs in the iOS and Android apps
widget_color: The widget uses the dark blue brand colour
legal_reviewer: Hannah in legal signs off on new disclaimers
disclaimer_text: Investment replies end with a not financial advice line
finance_agent: The treasury assistant answers questions on cash positions
finance_source: Cash figures come from the SAP export at 07:00
sap_delay: The SAP file is sometimes empty on the first of the month
model_ban_region: EU customers must be served from Frankfurt only
gateway_key_rotation: Provider keys are rotated every quarter
security_contact: Report leaks to Tomas, the security lead
pen_test: The last penetration test found nothing critical
mcp_servers: Notion and GitHub connectors are enabled for this workspace
notion_space: Runbooks are kept in the Notion space called Agent Ops
oncall_rotation: The rota changes each Wednesday at noon
team_lead: Arun leads the evaluation group
designer: Sofia draws the conversation flows in Figma
okr_quarter: This quarter we want to cut wrong answers by half
wrong_answer_cause: Most wrong answers come from outdated help articles
article_owner: Documentation is written by the customer education team
search_quality: Retrieval finds the correct article in 81 percent of cases
rerank_model: Results are reordered with cohere rerank 3.5
embedding_model: Text is embedded with text-embedding-3-large
trace_attribute_tenant: The span attribute acme.tenant holds the client name
user_id_format: End users are identified by a hashed email
session_definition: A session ends after 30 minutes of silence
bot_handoff_rate: Around 18 percent of chats end with a person
handoff_goal: Bring the share of chats passed to people under 12 percent
prompt_injection_case: A user once made the bot reveal its instructions through a pasted invoice
guardrail_vendor: Lakera screens incoming messages
image_support: Customers can upload photos of damaged goods
photo_check: Photos are judged by gemini-2.5-flash
video_calls: Not supported yet
export_format: Give tables as CSV files
chart_preference: Bar charts are fine, no pie charts
meeting_notes: Decisions from the Thursday sync go into the runbook
user_role: I am the product manager for the support agent
spelling: Use British spelling in everything you write
nickname: Call me Sam
review_count: Look at 50 traces before drawing a conclusion
`
  .trim()
  .split("\n")
  .map((text) => ({ key: text.slice(0, text.indexOf(": ")), text }));

export const QUESTIONS = [
  ["Which LLM should grade the answers?", "primary_judge_model"],
  [
    "Who do I talk to before I edit the helpdesk bot's instructions?",
    "support_bot_owner",
  ],
  ["How much can the bot reimburse on its own?", "refund_policy_threshold"],
  [
    "Where can I find real user conversations of the store helper?",
    "prod_project_name",
  ],
  ["How fast does the phone bot have to be?", "latency_target"],
  ["What is the cut-off for made-up facts?", "hallucination_threshold"],
  ["Where should I announce that the service is down?", "incident_channel"],
  ["How do we cut articles before indexing them?", "retrieval_chunking"],
  [
    "When does the assistant pass the conversation to a person?",
    "escalation_rule",
  ],
  ["What subjects are off limits?", "banned_topics"],
  [
    "What is currently running in production for the help prompt?",
    "prompt_version_live",
  ],
  ["How long do we keep logs?", "data_retention"],
  ["What happens if Anthropic has an outage?", "fallback_model"],
  ["How much may we pay for grading each month?", "budget_monthly"],
  [
    "Why does the basket step keep failing with timeouts?",
    "error_cluster_known",
  ],
  ["Can I ship on Christmas?", "release_freeze"],
  ["Which client is the most important one?", "customer_vip"],
  ["What database should I write queries for?", "sql_dialect"],
  ["Which system converts audio to words?", "transcription_vendor"],
  ["Where do I file a defect?", "ticket_system"],
  ["How expensive is one conversation?", "cost_per_chat"],
  ["What rating are we hoping to get from users?", "csat_target"],
  [
    "What must a caller prove before we tell them about their purchase?",
    "identity_check",
  ],
  ["How many days does somebody have to return a product?", "return_window"],
  ["Which score did we turn off, and why?", "eval_disabled"],
  ["May we train on real conversations?", "training_data_ban"],
  ["Where is data of European clients processed?", "model_ban_region"],
  ["Whom do I tell about a leaked secret?", "security_contact"],
  ["What is the main reason for incorrect replies?", "wrong_answer_cause"],
  ["What should I call you?", "nickname"],
];

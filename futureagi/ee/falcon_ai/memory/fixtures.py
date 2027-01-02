"""A made-up workspace for ``recall_check``: 330 memories and 154 questions.

The workspace belongs to "Kestrel", a chat and phone agent for online shops. No name,
shop or number in it is real. Nearly every needed memory is asked for twice: by
somebody who remembers how it was put (``same``), and by somebody who does not.

Three things make the measurement hard on purpose:

- The second kind of question was written without the words of the memory where a person
  would not use them.
- Most needed memories have a double that differs in one detail, or an older decision
  that no longer holds.
- The needed ones lie evenly over all ages, and the prompt holds about one in twenty.

``LONGER`` puts a question into a longer message, as people send them: with a story
around it, or with a log or JSON pasted beside it.
"""

from __future__ import annotations

import datetime as dt
import json
import random
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

# key | memory | what its double says instead (old>new) | question | kind
# paraphrase: in other words. same: in the memory's words. language: in another one.
_FACTS = """
# quality
judge_refund | The judge refund_handled passes only when the agent names the amount and the day the money arrives. | refund_handled>exchange_handled;the amount and the day the money arrives>the new size and the day it ships | What does the bot have to tell shoppers who send something back for our check to go green? | paraphrase
gate_groundedness | No release when groundedness on checkout-golden is below 0.82. | groundedness>politeness;0.82>0.95 | How far may answers drift from the sources before we stop shipping? | paraphrase
grader_final | The last review before launch is graded by Claude Opus. Turing Flash is only for smoke runs. | last review before launch>nightly run;Claude Opus>Turing Large | Which LLM do we trust with the big check at the end? | paraphrase
labels_dispute | Every row gets two annotators. If they disagree, Hannah Weiss has the last word. | row>recording;Hannah Weiss>Pavel Dvorak | Two people rated the same answer differently, who settles it? | paraphrase
bleu_gone | We no longer look at BLEU. It rewarded short answers. The rubric support-quality took its place. | BLEU>ROUGE;short answers>copied sentences;support-quality>summary-quality | Why did we drop that old translation score? | paraphrase
hallucination_rule | An invented fact counts as a hallucination only when it is about our own shops or their products. | An invented fact>A wrong tone;a hallucination>an incident;our own shops or their products>a named person | The bot made up something about the weather. Is that a fail? | paraphrase
human_sample | Each week 60 random chats are read by hand, 20 of them in German. | chats>calls;60>15;20>5 | How many conversations do we check manually? | paraphrase
eval_budget | One evaluation run may cost 40 dollars. Anything above needs a yes from finance. | evaluation run>training run;40>900;finance>the board | How expensive can grading get before I have to ask? | paraphrase
# data
golden_support | The current golden set for support is support-golden-v7. In v6 the labels were wrong. | support is>sales is;support-golden-v7>sales-golden-v3;v6>v2 | Which labelled examples should I test the helpdesk bot on? | paraphrase
naming_datasets | Datasets are called product-purpose-week, for example checkout-refunds-2026w31. | Datasets>Dashboards;product-purpose-week>team-topic;checkout-refunds-2026w31>voice-latency | I'm about to upload a new table of test cases. What title should it get? | paraphrase
sampling_live | We store 10 percent of the live traces and every one with an error. | live>staging;10 percent>all | I can't find yesterday's conversation in the logs. Do we even record everything? | paraphrase
trace_tags | A trace needs the tags tenant, channel and release, or the weekly report leaves it out. | trace>call;tenant, channel and release>line, language and shop;weekly>monthly | Why don't my runs show up in the numbers we get every Monday? | paraphrase
synthetic_only | Staging holds synthetic customers only. Nobody copies production rows there, not even for one test. | Staging>The demo shop;synthetic customers>twelve invented orders | Can I load a few real clients into the test environment to reproduce a bug? | paraphrase
index_time | The vector index is rebuilt at 02:30 Berlin time, which takes 40 minutes. | vector index>sales report;02:30>06:15;40>5 | I changed an article this afternoon. When will search know about it? | paraphrase
warehouse_source | Revenue figures come from the table finance.orders_net. The one in analytics is a day late. | Revenue>Ticket;finance.orders_net>care.tickets_all;analytics>exports | Which place has the right sales totals? | paraphrase
# release
deploy_signoff | Elena Costa signs every production release. When she is away, Omar Haddad does. | production>app store;Elena Costa>Greta Lind;Omar Haddad>Yuki Mori | Whose OK do I need to go live if the usual person is on holiday? | paraphrase
branch_rule | Production is built from the branch release and never from main. | Production is>The preview is;release>develop | Where do I merge a fix so that customers get it? | paraphrase
freeze_season | Between 15 November and 3 January only fixes for incidents go out. | 15 November and 3 January>1 and 14 August;incidents>the billing team | Can we launch the new flow for Black Friday? | paraphrase
rollback_first | When a release goes wrong we roll back first and look for the cause later. The button is in Argo. | release>migration;roll back first and look for the cause later>stop writes and call the database team;Argo>the runbook | Everything broke after the last deploy. Do I debug or revert? | paraphrase
flag_checkout | The new checkout sits behind the flag slim_checkout and is on for a fifth of Spain. | new checkout>new search page;slim_checkout>fast_find;Spain>Italy | Who can already see the redesigned payment page? | paraphrase
semver_prompts | A prompt gets a new major version only when its output format changes. | prompt>tool;output format>arguments | I only fixed a typo in the template. How do I bump it? | paraphrase
# service
return_window | Shoppers can return things within 30 days, sale items within 14. | Shoppers>Business customers;30>60;14>7 | Somebody wants to give back a discounted jacket after three weeks. OK? | paraphrase
handover_two | After two wrong answers in a row the agent hands the chat to a person and says so. | two wrong answers in a row>a question about a lawyer;a person>the legal team | At which point does the assistant stop trying and fetch a colleague? | paraphrase
no_discount | The agent never promises a voucher. It may offer free shipping once per order. | a voucher>a delivery date;free shipping>a callback | A client is upset, may the bot give them money off? | paraphrase
greeting_name | The greeting does not mention that the agent is called Kes. Shoppers found it childish. | greeting>e-mail footer;is called Kes>is an AI;childish>obvious | Should the bot introduce itself by name? | paraphrase
sie_form | Shoppers from Germany are addressed with Sie, those from the Netherlands with je. | Germany>Austria;the Netherlands>Flanders;je>u | How formal should replies be for someone from Berlin? | paraphrase
platinum_queue | Accounts tagged platinum skip the queue and land with Lina's team. | platinum>school;Lina's>Mateo's | How do we treat our most valuable buyers? | paraphrase
night_mode | From 22:00 to 07:00 nobody answers chats. The agent offers a call back in the morning. | 22:00 to 07:00>12:00 to 13:00;chats>the hotline;in the morning>after lunch | What happens when somebody writes to us at 3 am? | paraphrase
answer_length | A chat answer has at most 90 words, an e-mail 250. | A chat answer>A push message;90>12;an e-mail 250>a letter 400 | Our replies feel long. Is there a limit? | paraphrase
order_lookup_first | The agent has to call order_lookup before it says anything about a delivery date. | order_lookup>stock_level;a delivery date>availability | The bot told someone their parcel comes tomorrow without checking. What should it have done? | paraphrase
# voice
silence_limit | On the phone a pause of more than 1.8 seconds counts as a failed turn. | On the phone>In the outbound test;1.8>4 | How long may the caller wait for a reaction? | paraphrase
voice_persona | The phone voice is called Mira, medium speed, no background music. | phone>training;Mira>Jon;medium>slow | Which speaker do we use for calls? | paraphrase
barge_in | Callers may interrupt the agent at any time, except while it reads the terms of a contract. | Callers>Testers;the terms of a contract>an order number | Can people talk over the robot? | paraphrase
speech_vendor_end | The contract with the speech vendor ends on 30 September and has three months' notice. | speech>translation;30 September>31 January;three months'>two weeks' | By when do we have to cancel the company that does our text to speech? | paraphrase
number_reading | Order numbers are read out in groups of three digits. | Order numbers>Phone numbers;three>two | Callers mishear their order ID, how should it be spoken? | paraphrase
# team
owner_search | Ravi Menon owns search. Ask Ingrid Solberg when he is not there. | search>billing;Ravi Menon>Tomas Vlk;Ingrid Solberg>Aiko Tan | Results on the site are bad and the responsible person is off sick. Who else can help? | paraphrase
channel_urgent | Outages go to #kes-fire, anything else to #kes-help. | Outages>Leaked data;#kes-fire>#kes-security | Where do I shout when the whole thing is down? | paraphrase
standup_board | The morning meeting looks at the dashboard Kestrel Daily. Kestrel Classic stays for the auditors. | morning>quarterly;Kestrel Daily>Kestrel Board;the auditors>old links | Which charts do I open before we talk at nine? | paraphrase
language_docs | Specs are written in English, notes for shops in the language of the shop. | Specs>Contracts;English>German;notes for shops>summaries | I'm drafting a technical design. Is German fine? | paraphrase
deflection_goal | The board judges us by deflection, the share of chats without a person. The goal for this year is 46 percent. | The board>The sales team;deflection, the share of chats without a person>conversion, the share of chats with an order;46>12 | What number does management want to see for conversations the bot closes alone? | paraphrase
friday_quiet | No meetings on Friday. Decisions wait until Monday unless a shop is down. | Friday>Wednesday afternoon;Monday>Thursday | Can I invite everybody to a workshop at the end of the week? | paraphrase
# money
invoice_rounding | Amounts are shown net and in the currency of the contract. We never convert. | Amounts>Shipping fees;net>gross | A Swiss client asks why prices are without tax. Is that on purpose? | paraphrase
late_payment | A shop that has not paid for 45 days loses the phone channel first, the chat stays. | 45>10;the phone channel first, the chat stays>its sandbox, nothing else changes | What do we switch off when somebody owes us money? | paraphrase
trial_length | A trial runs 21 days and includes 500 conversations. | A trial>A pilot with a contract;21>90;500>20,000 | How long can new prospects play with it for free? | paraphrase
partner_cut | Agencies get 15 percent of the first year for each shop they bring. | Agencies>Employees;15 percent>a bonus of 2 percent | What do we pay someone who refers a client? | paraphrase
# privacy
mask_before_store | Mail addresses and phone numbers are masked before a trace is stored. Order numbers stay. | trace>recording;Order numbers>First names | Which personal details never end up in our logs? | paraphrase
threat_legal | Whoever mentions a lawyer, a court or the press goes to legal@kestrel.example at once. | a lawyer, a court or the press>an injury or an accident;legal@kestrel.example>safety@kestrel.example | A customer says he will sue us. What now? | paraphrase
export_purge | A shop's export is deleted after 14 days. Two days earlier it gets a mail. | A shop's export>An audit file;14 days>400 days;Two days>A month | How long can a client still fetch an old download? | paraphrase
subprocessors | A new subprocessor is announced to the shops 30 days ahead, by Birgit Lang. | subprocessor>price list;30>60;Birgit Lang>Noor Aziz | We want to add another cloud provider that sees user data. Do we have to tell anyone? | paraphrase
# platform
api_quota | A partner's API key may send 50 requests per second. | A partner's>A trial;50 requests per second>300 requests per day | An integrator gets 429 errors, what are they allowed? | paraphrase
hook_retries | If a shop's endpoint is down we send the webhook five more times within one hour, then we drop it. | endpoint is down>mailbox is full;webhook>mail;five more times within one hour>once more the next day | The client's server was offline for a while. Did they miss our notifications for good? | paraphrase
model_down | When the main model fails twice the run goes on with Gemini and gets the tag fallback. | main model>speech model;Gemini>stored audio;fallback>canned | What does the system do if the AI provider has an outage? | paraphrase
context_cut | A conversation is summarised once it has used 60,000 tokens. | conversation>research run;60,000>400,000 | When do we shorten the history of a chat? | paraphrase
naming_prompts | Prompt templates are named area/purpose/language, for example support/refund/de. | Prompt templates>Alerts;area/purpose/language>severity/service;support/refund/de>high/search | How are prompt templates named? | same
staff_login | Staff sign in through Okta, partners with a link by mail. | Staff>Shop owners;Okta>their shop account | Which provider handles staff sign in? | same
redteam_day | The red team test runs on the first Monday of the month against staging. | red team>load;first Monday>last Wednesday | On which day is the red team test? | same
report_zone | The weekly report is in Europe/Berlin time, raw data in UTC. | weekly report>invoice run;Europe/Berlin>America/New_York | In which time zone is the weekly report? | same
survey_delay | The satisfaction survey goes out four hours after the chat, once a month per person at most. | satisfaction survey>product tour;four hours>two days | When does the satisfaction survey go out? | same
# language
incident_page | What to do in an incident is on the wiki page Kestrel Runbook 3. | in an incident>on the first day;Kestrel Runbook 3>Kestrel Start | Wo steht, was bei einer Störung zu tun ist? | language
invoice_day | Invoices are created on the second working day of the month. | Invoices>Payslips;second working day>25th | ¿Qué día se generan las facturas? | language
orders_db | Orders are stored in Postgres, events in ClickHouse. | Orders>Sessions;Postgres>Redis | 订单数据存在哪个数据库里？ | language
human_hours | People answer from 08:00 to 18:00 on working days. | People>Technicians;08:00 to 18:00>10:00 to 14:00 | À quelle heure peut-on parler à quelqu'un de l'équipe ? | language
live_languages | The agent speaks English, German, Spanish and Polish. Turkish follows in spring. | The agent speaks>The website is in;Polish>Czech;Turkish>Greek | क्या असिस्टेंट अभी तुर्की में जवाब दे सकता है? | language
gift_cards | Gift cards cannot be paid out in cash, only used for a new order. | Gift cards>Loyalty points;paid out in cash>moved to another account | Posso trocar um vale-presente por dinheiro? | language
moebel_ruecksendung | Möbel werden beim Kunden abgeholt, nie im Paket zurückgeschickt. Die Abholung kostet 29 Euro. | Möbel>Fahrräder;29>49 | How does somebody return a sofa and what does it cost? | language
loeschanfragen | Löschanfragen müssen innerhalb von sieben Tagen erledigt sein. Zuständig ist Jens Kohl. | Löschanfragen>Auskunftsanfragen;sieben>zwanzig;Jens Kohl>Lea Brandt | How fast must we erase a person's data when they ask for it? | language
pagos_tarjeta | Los pagos con tarjeta pasan por Adyen, las transferencias por el banco. | tarjeta>vale;Adyen>la tienda | Which company processes our card payments? | language
zh_approval | 生产环境的发布需要两位同事批准，紧急修复只需要一位。 | 生产>测试;两位>三位 | How many colleagues must approve a production rollout? | language
ja_recordings | 通話の録音は90日間保存され、その後削除されます。 | 通話>画面;90>10 | How long do we keep recorded calls? | language
hi_model | हिंदी के जवाब बड़ा मॉडल लिखता है, छोटा मॉडल वहाँ गलतियाँ करता है। | हिंदी>तमिल;बड़ा>नया | Why don't we use the small model for Hindi? | language
"""

# key | the decision that holds now | the old one | question. The old one is older.
_DECISIONS = """
# release
release_days_new | We release on Tuesday and Thursday before noon. Friday releases ended in May. | We release on Friday afternoon, when few shoppers are online. | Is it fine to ship something tomorrow, on Friday?
# service
callback_now | The agent offers a call back within two hours. We promised one hour and missed it too often. | The agent offers a call back within one hour. | What waiting time may the bot promise for a phone call from us?
emoji_now | No emojis in answers any more, also not in the app. | One emoji per answer is welcome, it makes the agent friendly. | Can replies have a smiley?
# quality
threshold_tone_now | Tone needs 0.7 to pass. With 0.9 we refused good answers. | Tone needs 0.9 to pass. | Which score is enough for how friendly an answer sounds?
# platform
embedding_now | Search uses the embedding model bge-m3 since the summer. | Search uses text-embedding-3-large. | What turns our articles into vectors these days?
region_now | New shops are hosted in Frankfurt. | New shops are hosted in Dublin. | In which data centre does a client land that signs today?
# money
price_chat_now | A resolved chat costs a shop 0.55 euros. | A resolved chat costs a shop 0.80 euros. | What do we charge per solved conversation?
# team
oncall_now | On-call changes hands on Wednesday at ten. | On-call changes hands on Monday at nine. | When does the next person take over the pager?
# privacy
consent_now | The phone agent asks for consent before it records, in every country. | The phone agent asks for consent only in Germany and Austria. | Do we need permission to tape a call from Spain?
# data
annotation_tool_now | Annotators work in our own queue, no longer in spreadsheets. | Annotators get a spreadsheet each Monday. | Where do people enter their ratings?
"""

# The same facts and decisions, asked by somebody who remembers how they were put.
_SAME = """
When does the judge refund_handled pass? | judge_refund
Below which groundedness on checkout-golden is there no release? | gate_groundedness
Who grades the last review before launch? | grader_final
Who has the last word when two annotators disagree about a row? | labels_dispute
Which rubric took the place of BLEU? | bleu_gone
When does an invented fact count as a hallucination? | hallucination_rule
How many random chats are read by hand each week? | human_sample
How many dollars may one evaluation run cost? | eval_budget
Which golden set is the current one for support? | golden_support
How are datasets called? | naming_datasets
What percent of the live traces do we store? | sampling_live
Which tags does a trace need for the weekly report? | trace_tags
Does staging hold synthetic customers only? | synthetic_only
When is the vector index rebuilt? | index_time
Which table do the revenue figures come from? | warehouse_source
Who signs every production release? | deploy_signoff
From which branch is production built? | branch_rule
What goes out between 15 November and 3 January? | freeze_season
Where is the button to roll back a release? | rollback_first
Which flag is the new checkout behind? | flag_checkout
When does a prompt get a new major version? | semver_prompts
Within how many days can shoppers return sale items? | return_window
What does the agent do after two wrong answers in a row? | handover_two
May the agent promise a voucher? | no_discount
Does the greeting mention that the agent is called Kes? | greeting_name
Are shoppers from Germany addressed with Sie? | sie_form
Where do accounts tagged platinum land? | platinum_queue
Who answers chats from 22:00 to 07:00? | night_mode
How many words may a chat answer have? | answer_length
What does the agent have to call before it names a delivery date? | order_lookup_first
How many seconds of pause on the phone count as a failed turn? | silence_limit
What is the phone voice called? | voice_persona
When may callers not interrupt the agent? | barge_in
When does the contract with the speech vendor end? | speech_vendor_end
In groups of how many digits are order numbers read out? | number_reading
Who owns search? | owner_search
To which channel do outages go? | channel_urgent
Which dashboard does the morning meeting look at? | standup_board
In which language are specs written? | language_docs
What is the goal for deflection this year? | deflection_goal
Are there meetings on Friday? | friday_quiet
Are amounts shown net or gross? | invoice_rounding
What does a shop lose first when it has not paid for 45 days? | late_payment
How many days does a trial run, and how many conversations does it include? | trial_length
How many percent of the first year do agencies get? | partner_cut
What is masked before a trace is stored? | mask_before_store
Where does a chat go when somebody mentions a lawyer or a court? | threat_legal
After how many days is a shop's export deleted? | export_purge
How many days ahead is a new subprocessor announced? | subprocessors
How many requests per second may a partner's API key send? | api_quota
How many more times do we send the webhook when the endpoint is down? | hook_retries
What happens when the main model fails twice? | model_down
After how many tokens is a conversation summarised? | context_cut
On which days do we release? | release_days_new
Within how many hours does the agent offer a call back? | callback_now
Are emojis allowed in answers? | emoji_now
Which score does tone need to pass? | threshold_tone_now
Which embedding model does search use? | embedding_now
Where are new shops hosted? | region_now
How many euros does a resolved chat cost a shop? | price_chat_now
When does on-call change hands? | oncall_now
When does the phone agent ask for consent? | consent_now
Where do annotators work? | annotation_tool_now
"""

# question | the memories it needs
_TWO = """
I want to ship on Thursday. Who signs, and which quality score must we reach? | deploy_signoff gate_groundedness
What is the maximum length of a reply, and at how many tokens is a chat cut? | answer_length context_cut
How long do we keep downloads for shops, and how long call recordings? | export_purge ja_recordings
The shop is down. Where do I report it and where is the checklist? | channel_urgent incident_page
Which test set and which judge model do I take for the final review of the support bot? | golden_support grader_final
Someone returns a sofa bought in the sale. How many days do they have, and who picks it up? | return_window moebel_ruecksendung
"""

_NONE = """
What is the capital of Portugal?
Write a haiku about rain.
Which laptop should I buy?
Translate "good morning" into Finnish.
What is 17 times 23?
"""

# What else stands in a longer memory of an area.
_AROUND = {
    "quality": """
{p} compared it on {n} conversations of {s}, by hand and with a judge.
A judge that sees only the last answer is too friendly, so it gets the whole chat.
The first version refused good answers and {p} rewrote the criteria in {m}.
Scores from before {m} cannot be compared with those of today.
Look at the explanation as well, the score alone hides the reason.
For {s} there is a second rubric, because their products need a warning text.
We talk about the worst ten answers every week, {p} brings them.
When the judge and a person disagree in more than one of ten cases, we change the judge.
A row without an expected answer is left out and does not count as passed.
{p} keeps a list of answers that everybody liked, for new annotators.
Run it on one shop first, a full run takes {n} minutes.
If only {s} gets worse, look at their help pages before you touch the agent.
A higher score with longer answers is no progress, compare the length too.
The examples in the judge are from {m} and should be renewed.
""",
    "data": """
The import runs on {n} workers and {p} gets a message when it stops.
Rows from {s} are marked, because their order numbers look different.
{p} cleaned out duplicates in {m}, about {n} of them.
Do not sort by the column created, it is the time of the import.
If a column is missing, ask {p} before you add one by hand.
The numbers for {m} are too low, part of the traffic was lost.
There is a copy for experiments. It may be a week old.
A change to the columns breaks the export of {s}, so tell {p} first.
Empty rows are allowed, they come from chats that ended before the first answer.
{p} reads a sample of {n} rows after every import.
Test traffic from our own office has the tag internal and is left out.
In {m} the time zone was wrong for a week, those rows have a note.
A file above {n} megabytes has to be split, the upload stops otherwise.
Ask {s} before you show their rows to another shop.
""",
    "release": """
{p} wrote the checklist, it has {n} points and takes half an hour.
In {m} we skipped a step and {s} had no search for {n} minutes.
The changes go to {s} first, they agreed to be the pilot.
Tests that fail now and then are not a reason to go on, {p} looks at them.
After it is out, somebody stays online for {n} minutes.
The notes for shops are written by {p} and go out the same day.
A change to the database goes out alone, never together with new code.
Ask in the thread of the week before you start.
The build takes about {n} minutes, longer when search is part of it.
If {p} finds a problem in the morning, we wait for the next day.
The app needs an extra day, because the stores look at it first.
Shops on their own servers get it {n} days later.
We count how often we had to go back, in {m} it was twice.
Screenshots for the notes come from the demo shop and never from {s}.
""",
    "service": """
{s} asked for an exception and got one until {m}.
Before that every team did it in its own way, and shoppers noticed.
{p} collected {n} complaints about this in {m}.
It holds for chat, mail and the app. For the phone there is a shorter version.
If a shopper insists, the agent repeats it once and then offers a person.
The text for it is in the help centre, and {p} keeps it up to date.
Shops can change the wording but not the rule.
In a test with {s} fewer people wrote a second time.
Children sometimes write too, then the agent asks for a parent.
The most common mistake is that the agent says it twice.
{p} reads the chats of {s} on Thursday and marks what sounds wrong.
For gifts the rule is the same, but the buyer must not be named.
In {m} the text was too friendly and people took it for advertising.
If the shop is closed for holidays, its own text comes first.
""",
    "voice": """
{p} listened to {n} calls from {s} to find this out.
On bad lines it is worse, above all in trains.
With older callers a slower pace works better.
The script for it was changed in {m}, the recordings before that sound different.
We tried it the other way round in {m} and more people hung up.
The transcript often has it wrong, so listen to the call itself.
{s} wants its own version, {p} talks to them.
It has to sound the same in every language, {p} checks that.
A cough or a door is not an answer, the agent waits for words.
At the end of a call the agent says what happens next.
{p} found {n} calls where the line was dead from the start.
For {s} calls come from cars, so the first sentence is short.
Names of streets are the hardest part, {p} collects the wrong ones.
A test call costs money too, so do not run {n} at once.
""",
    "team": """
{p} started this in {m} and will ask again after {n} weeks.
New colleagues hear about it on their first day.
If you cannot come, tell {p} the day before.
For {s} there is a separate meeting with their own people.
We tried it differently in {m}, and nobody knew who was responsible.
Holidays are in the calendar of the team, not in the chat.
Please do not write to {p} directly, others want to read it too.
The list of names is long, {p} keeps it in the wiki.
When two people want different things, {p} decides within a day.
We write down who was there, but not who said what.
In {m} we had {n} open points, most of them were duplicates.
People in other time zones read it later, so write whole sentences.
Interns may join, but they do not have to say anything.
{p} was against it at first and now defends it.
""",
    "money": """
{p} agreed on this with {s} in {m}.
Old contracts keep their terms until they are renewed.
In the offer it stands on page two, and many read over it.
Finance checks it at the end of the quarter, {p} sends the list.
There were {n} questions about it in {m}, so we changed the wording.
A discount above {n} percent needs a yes from {p}.
The amounts in the demo are invented.
For shops outside of the EU ask {p}, the tax is different.
{s} pays once a year and gets {n} euros back for it.
A credit note needs the number of the old bill.
{p} answers questions from the bank, nobody else.
We never talk about what another shop pays.
The calculation is in a sheet of {p}, the first tab is out of date.
In {m} the exchange rate was typed in by hand and was wrong.
""",
    "privacy": """
{p} checked this with the lawyers in {m}.
An audit by {s} found {n} cases where we did it wrong.
The rule is older than the product and still holds.
If you are not sure, treat it as personal data and ask {p}.
It is part of the contract with {s}, so an exception needs a signature.
Screenshots count too, also those in tickets.
We tell a shop within one day when something went wrong.
The full text is with {p}, this is only the short form.
Backups follow {n} days later, that is allowed.
If a shop asks in writing, {p} answers and nobody else.
Test data with real names is a mistake and has to be reported.
In {m} an old laptop was the problem and not the software.
Voice counts as personal data, even without a name.
{s} sent {n} questions about it, the answers are in their folder.
""",
    "platform": """
{p} measured it in {m} with {n} shops at the same time.
The dashboard shows it with a delay of {n} minutes.
{s} has a higher limit, because their sale starts at midnight.
When it changes, the documentation for partners has to change as well.
The old setting still exists, but nothing reads it.
In {m} a wrong value took down search for {n} minutes.
{p} wants to replace it next year, until then please leave it alone.
Locally it behaves differently, test it on staging.
The alarm rings only after {n} minutes, so look at the graph as well.
{p} has the password for the console, there is a second one in the safe.
Do not raise the limit during a sale, {s} noticed it at once.
The log says too little about it, search for the request ID.
It was {n} times slower before {m}, when we changed the cache.
A restart helps for an hour and hides the reason.
""",
}
_AROUND["language"] = _AROUND["service"]

_PEOPLE = """Ravi Elena Hannah Tomas Aiko Lina Omar Birgit Ingrid Noor Pavel Sofia Mateo
Yuki Greta Jens Priya Samir""".split()
_FAMILY = "Berg Silva Novak Haas Okoro Lindgren Rossi Kaya".split()
_MONTHS = """January February March April May June July August September October November
December""".split()
_SHOPS = """Lindqvist Living|Casa Verde|Nordlicht Outdoor|Petit Bateau Bleu|Tokio Stationery
Radhaus Meyer|Olivar Foods|Hygge Kids|Alpina Ski|Kaffeewerk|Bloom & Stem|Velvet Sofa Co
Pixel Parts|Sari House|Tierwelt|Brass Lamp|Old Harbour Books|Zeleny Garden|Mint Pharmacy
Studio Kuro|Northwind Tea|Bari Shoes|Glow Skincare|Puzzle Attic""".replace(
    "\n", "|"
).split("|")
_TOPICS = """loyalty points|warranty|address changes|vouchers|parcel lockers|size advice
store finder|newsletter|complaints|repairs|click and collect|price match|stock alerts
product reviews|student discount|wholesale|gift wrapping|recycling|spare parts
subscriptions""".replace("\n", "|").split("|")

# The rest of the workspace: true, saved, and never asked for.
_OTHERS = """
# service
{s} | {s} sells through the app only. Their contact is {q}, best reached in the morning.
{s} | {s} has {n} branches, and the agent has to know the opening hours of each.
{s} | At {s} questions about {t} go to their own team, {q} has the address.
{t} form | The form for {t} has {n} fields. The last one is optional, but {s} needs it.
{t} page | The help page about {t} is by {q} and was last changed in {m}.
{t} translation | The texts about {t} are translated by {q}. In {m} the Polish one was wrong.
# money
{s} | {s} renews in {m}. {q} wants to see the numbers for {t} before that.
# quality
{t} prompt | The prompt for {t} is at version {n}. {q} shortened it in {m}.
{t} judge | The judge for {t} has {n} criteria. {q} is not happy with the last one.
{t} experiment | The experiment with {t} in {m} won by {n} points at {s} and lost everywhere else.
# data
{t} dataset | The dataset for {t} has {n}12 rows, a third of them from {s}.
{t} numbers | In {m} there were {n}40 chats about {t}, most of them from {s}.
# platform
{t} connector | The connector for {t} syncs every {n} minutes. {s} switched it off.
# team
{q} | {q} likes tables more than prose, with {t} in the first column.
{q} | {q} wants drafts about {t} by {m}, in bullet points, one page at most.
{q} | {q} works from {s} two days a week and answers late on those days.
"""

_NEWEST = dt.datetime(2026, 12, 30, 12, tzinfo=dt.UTC)
_MEMORIES = 330


@dataclass(frozen=True)
class Question:
    text: str
    needs: tuple[str, ...]  # IDs of the memories that answer it
    kind: str


def _lines(table: str) -> list[tuple[str, list[str]]]:
    """(area, fields) of each line."""
    area, lines = "", []
    for line in table.strip().splitlines():
        if line.startswith("# "):
            area = line[2:]
        else:
            lines.append((area, [field.strip() for field in line.split(" | ")]))
    return lines


def _double(text: str, changes: str) -> str:
    for change in changes.split(";"):
        old, new = change.split(">")
        if old not in text:
            raise ValueError(f"{old!r} is not in {text!r}")
        text = text.replace(old, new)
    return text


def _workspace() -> tuple[list[dict[str, Any]], list[Question]]:
    """The memories, newest first, as Postgres returns them, and the questions."""
    source = random.Random(20261231)

    def filled(text: str) -> str:
        pick = source.choice
        return text.format(
            p=pick(_PEOPLE),
            q=f"{pick(_PEOPLE)} {pick(_FAMILY)}",
            m=pick(_MONTHS),
            n=source.randrange(3, 60),
            s=pick(_SHOPS),
            t=pick(_TOPICS),
        )

    def in_full(area: str, text: str) -> str:
        """The memory as somebody saved it: often with what else there was to say."""
        wanted = source.choice([0, 0, 150, 300, 450, 600, 800, 1_000, 1_250, 1_450])
        around = _AROUND[area].strip().splitlines()
        if wanted > 1_000:
            around += _AROUND["team"].strip().splitlines()
        before: list[str] = []
        after: list[str] = []
        for line in source.sample(around, len(around)):
            line = filled(line)
            if len(text) + len(line) < wanted:
                wanted -= len(line) + 1
                (before if source.random() < 0.4 else after).append(line)
        return " ".join([*before, text, *after])

    needed: dict[str, str] = {}
    other: list[tuple[str, str]] = []
    replaced: dict[str, tuple[str, str]] = {}
    questions: list[tuple[str, list[str], str]] = []
    for area, (key, text, changes, question, kind) in _lines(_FACTS):
        needed[key] = in_full(area, text)
        other.append((f"{key}_{len(other) + 2}", in_full(area, _double(text, changes))))
        questions.append((question, [key], kind))
    for area, (key, text, before, question) in _lines(_DECISIONS):
        needed[key] = in_full(area, text)
        replaced[key] = (key.removesuffix("_now").removesuffix("_new"), before)
        questions.append((question, [key], "changed"))
    for table, kind in ((_SAME, "same"), (_TWO, "two")):
        for _, (question, keys) in _lines(table):
            questions.append((question, keys.split(), kind))
    questions += [(question, [], "none") for question in _NONE.strip().splitlines()]

    patterns = _lines(_OTHERS)
    while len(needed) + len(other) + len(replaced) < _MEMORIES:
        area, pattern = patterns[len(other) % len(patterns)]
        key, text = filled(" | ".join(pattern)).split(" | ")
        key = f"{key.lower().replace(' & ', ' ').replace(' ', '_')}_{len(other)}"
        other.append((key, in_full(area, text)))

    # The needed ones at even distances, the rest anywhere, an old decision behind the
    # one that has replaced it.
    source.shuffle(other)
    order = source.sample(sorted(needed), len(needed))
    step = _MEMORIES / len(order)
    places = {
        round((at + 0.5) * step): (key, needed[key]) for at, key in enumerate(order)
    }
    free = [at for at in range(_MEMORIES) if at not in places]
    for key in reversed(order):
        if key in replaced:
            now = next(at for at, memory in places.items() if memory[0] == key)
            at = source.choice([at for at in free if at > now])
            free.remove(at)
            places[at] = replaced[key]
    places.update(zip(free, other, strict=True))

    memories: list[dict[str, Any]] = [
        {
            "id": f"memory-{at:03d}",
            "key": places[at][0],
            "value": places[at][1],
            "updated_at": _NEWEST - dt.timedelta(hours=26 * at),
        }
        for at in range(_MEMORIES)
    ]
    ids = {memory["key"]: memory["id"] for memory in memories}
    return memories, [
        Question(text, tuple(ids[key] for key in keys), kind)
        for text, keys, kind in questions
    ]


MEMORIES, QUESTIONS = _workspace()


# ── Longer messages ───────────────────────────────────────────────────────────

_STORY = """
Hi, sorry for the long message, it has been a messy week and I want to get everything
out of my head before the weekend. We had the review with the customer on Tuesday and
most of it went fine, although the connection dropped twice and we had to repeat the
first part. They liked the new reports, they were less happy about the wording in some
of the answers, and they asked again when the next version will be ready. I told them
that we are working on it and that somebody would come back to them with a date. After
that I spent most of the afternoon looking at conversations from last month, because one
of their managers had sent a list with examples that looked wrong to her. Some of them
were really wrong, some were only a little unfriendly, and two of them were not even
ours. I put the list into a spreadsheet and added a column for what I think happened,
but I did not finish it. On Wednesday the office internet was down for an hour, so I
worked from the café across the street and answered mails from my phone. One of the
mails was from the new colleague who starts next month, she wanted to know what to read
before her first day. I sent her the usual links and the document that we wrote together
in summer, which is probably out of date by now. Then there was the call with the
agency, who want to know whether we can support one more shop before the end of the
quarter. I said that it depends on how much they want us to change, and that a standard
setup is always faster than a special one. They promised to send their requirements, and
of course nothing has arrived yet. In the evening I noticed that one of my test runs was
still going from the day before, and I stopped it, because it did not make sense any
more. I also found out that the numbers in my presentation were from the wrong week, so
I had to do the charts again. If anybody asks, the old file is still in my folder,
please do not use it. Yesterday was mostly meetings. In the first one we talked about
priorities, and everybody agreed that there are too many of them. In the second one we
looked at the plan for next year, which still has a lot of question marks in it. The
third one was cancelled, which was the best news of the day. In between I tried to
reproduce the problem that was reported last Friday, where an answer came back in the
wrong language. I could see it once, and after that never again, no matter what I did.
My guess is that it has to do with the browser settings, but I am not sure, and I do not
want to blame anybody before I know more. By the way, the coffee machine on the second
floor is broken again, and the one downstairs only takes coins. Somebody should call the
company, but nobody knows who is responsible for it. There is one more thing that I keep
forgetting. When I was going through the settings I saw some options that I had never
noticed, and I would like to understand what they do before I touch them. I asked in the
channel, but the answers were all different, and in the end I was more confused than
before. Maybe we should write these things down in one place, so that not everybody has
to find out on their own. I am happy to start with a first draft if somebody checks it
afterwards. The other topic is the workshop in spring. We need a room for about twenty
people, something to eat, and ideally a speaker who has done this kind of project
before. I have two names in mind, but I want to talk to them first. If you know somebody
who is good and not too expensive, please tell me. I also promised to collect ideas for
the demo, because the last one was too long and people started to look at their phones.
It should be short, it should show something real, and it should not depend on the
network of the hotel. A friend of mine did something similar for a bank, and he said
that the preparation took three weeks, which sounds like a lot to me. What else happened
this week? The search for an apartment for our guest from abroad took longer than
expected, because everything near the station is booked. In the end we found something
small, but quiet, and he can walk to the office in ten minutes. He arrives on Sunday
evening and will join us for the planning on Monday morning. Please be nice to him, he
had a long journey and he does not know the city. I also want to say thank you to
everybody who helped with the move of the boxes last week. It was more work than we
thought, and without you it would have taken the whole weekend. There are still some
cables and two old screens in the corner, if you need one, just take it. For today I
have planned to finish the spreadsheet, write the summary for the customer and clean up
my notes. If there is time left, I want to read the article that was shared yesterday,
because the headline sounded interesting. And I would like to leave a little earlier,
since my daughter has a concert at school. Before I forget it, the customer also asked
for a contact person for the holidays, and I did not know whom to name. I think it would
be good if two people share it, so that nobody has to look at the phone all day. We can
decide that next week, there is no rush. One last question about the spreadsheet, should
I keep the examples that were not ours, or does that only confuse people later on? I
would rather leave them in and mark them with a colour. Anyway, thanks for reading until
here, and sorry again for the length. I know that you have enough to do yourself.
"""


def _log() -> str:
    source = random.Random(3)
    lines = []
    for _ in range(70):
        module = source.choice(
            "orders.sync webhook.sender chat.agent search.index billing.invoices "
            "voice.session export.job release.check prompt.render".split()
        )
        said = source.choice(
            [
                "upstream timed out after 30000 ms",
                "retry 2 of 5 scheduled",
                "request finished",
                "cache miss for key",
                "token count above soft limit",
                "rate limit reached for tenant",
                "response language does not match the shop",
            ]
        )
        lines.append(
            f"2026-12-31T08:{source.randrange(60):02d}:{source.randrange(60):02d}Z "
            f"{source.choice(['INFO', 'WARN', 'ERROR'])} kestrel.{module} "
            f"request_id={source.randbytes(8).hex()} "
            f"status={source.choice([200, 429, 504])} "
            f"duration_ms={source.randrange(20, 31_000)} {said}"
        )
    return "\n".join(lines)


def _trace() -> str:
    source = random.Random(4)
    names = ["llm.call", "tool.order_lookup", "retriever.search", "guardrail.check"]
    spans = [
        {
            "span_id": source.randbytes(8).hex(),
            "name": source.choice(names),
            "model": source.choice(["claude-opus-5-6", "turing_flash", None]),
            "latency_ms": source.randrange(20, 9_000),
            "output_tokens": source.randrange(5, 900),
            "status": source.choice(["ok", "error"]),
            "attributes": {"customer.language": source.choice(["de", "es", "en"])},
        }
        for _ in range(25)
    ]
    return json.dumps({"project": "kestrel-chat", "spans": spans}, indent=2)


def _in_story(words: int, share: float, *, glued: bool = False) -> Callable[[str], str]:
    """In a story of so many words, behind this share of it."""
    story = _STORY.split()

    def end_of_sentence(at: int) -> int:
        while 0 < at < len(story) and story[at - 1][-1] not in ".?!":
            at += 1
        return at

    end = end_of_sentence(words)
    # People also forget the full stop before their question.
    at = end_of_sentence(int(words * share)) - (6 if glued else 0)
    before, after = " ".join(story[:at]), " ".join(story[at:end])
    return lambda question: f"{before} {question} {after}".strip()


LONGER: dict[str, Callable[[str], str]] = {
    "60 words, at the end": _in_story(60, 1.0),
    "180 words, in the middle": _in_story(180, 0.5),
    "1,000 words, at the start": _in_story(1_000, 0.0),
    "1,000 words, in the middle": _in_story(1_000, 0.5),
    "1,000 words, at the end": _in_story(1_000, 1.0),
    "1,000 words, no full stop": _in_story(1_000, 0.5, glued=True),
    "below a log": lambda question: f"{_log()}\n{question}",
    "above JSON": lambda question: f"{question}\n{_trace()}",
}

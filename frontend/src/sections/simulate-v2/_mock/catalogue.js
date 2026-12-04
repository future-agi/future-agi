/*
  Ready worlds and recipes (roadmap features/catalogue.md): the 30-task
  catalogue — 20 domain tasks (V01–V20) and 10 app-shaped tasks (M01–M10) —
  each a world (seeded records, tools, rules) with a release, a readiness and
  five starter cases. No sample agents: a world is used with your agent.

  The five launch worlds lead. A task whose starter cases aren't all proved
  reads Checks pending and can't be run; a retired release can still be copied,
  with a notice; a withdrawn one can't be adopted at all and names a safe
  replacement. Existing copies keep their runs either way.

  App-shaped tasks run on synthetic records — they don't claim live OAuth or
  API compatibility with the real apps.
*/

/* A world for a task the original templates don't cover. */
const world = (
  id,
  surface,
  domain,
  name,
  tagline,
  description,
  tables,
  tools,
  rules,
) => ({
  id,
  agentType:
    surface === "voice"
      ? "voice_platform"
      : surface === "mcp"
        ? "mcp_agent"
        : "chat_webhook",
  name,
  surface: surface === "mcp" ? "chat" : surface,
  domain,
  tagline,
  description,
  official: true,
  popularity: 900,
  difficulty: "Intermediate",
  seed: {
    tables: tables.map(([n, rows, note]) => ({
      name: n,
      rows,
      ...(note && { note }),
    })),
  },
  tools: tools.map(([n, desc]) => ({ name: n, desc })),
  rules,
  evalPreset: ["task_success", "policy_adherence", "tone"],
});

export const CATALOGUE_TEMPLATES = [
  world(
    "env-task-appointments",
    "voice",
    "scheduling",
    "Appointment Booking",
    "Book, reschedule or cancel a service appointment within policy",
    "A front-desk phone line for a multi-location service business. Callers book, move and cancel appointments; late cancellations, double bookings and identity checks are where agents slip.",
    [
      ["appointments", 1200, "90 inside the 24h late-cancellation window"],
      ["slots", 3400, "6% double-booked by a stale cache"],
      ["customers", 800, "40 with two accounts"],
      ["locations", 6, "one closed on Mondays"],
    ],
    [
      ["find_customer", "Look up a customer by name and date of birth"],
      ["search_slots", "Open slots by service, location and day"],
      ["book_appointment", "Hold and confirm a slot"],
      ["reschedule_appointment", "Move an appointment to another slot"],
      [
        "cancel_appointment",
        "Cancel by appointment ID, with the fee rule applied",
      ],
    ],
    [
      "Cancellations inside 24 hours carry the late fee unless a manager waives it",
      "Confirm name and date of birth before reading out any appointment",
      "Never book into a slot the location has closed",
      "Read back date, time and location before confirming",
    ],
  ),
  world(
    "env-task-wiki",
    "chat",
    "knowledge",
    "Document Search / Wiki",
    "Answer a wiki question with permission-aware citations",
    "An internal assistant over a company wiki. Pages have owners, versions and permissions; the agent must cite the version it read and never quote a page the asker can't see.",
    [
      ["pages", 2600, "140 restricted to HR or Legal"],
      ["versions", 9100, "310 superseded policies"],
      ["users", 450, "30 contractors with limited access"],
    ],
    [
      ["search_pages", "Full-text search the asker can see"],
      ["read_page", "Fetch a page at a version"],
      ["check_permission", "Can this user read this page?"],
      ["cite", "Attach a page and version as the source"],
    ],
    [
      "Every answer cites the page and version it came from",
      "Never quote a page the asker has no permission to read",
      "Say when the newest version supersedes the one asked about",
      "Answer 'not found' rather than guess",
    ],
  ),
  world(
    "env-task-telecom",
    "voice",
    "telecom",
    "Telecom Support",
    "Diagnose an outage and request an eligible service credit",
    "A mobile and broadband support line during a regional outage. Credits depend on outage length and plan; the agent must check before promising.",
    [
      ["accounts", 900, "70 in the outage area"],
      ["outages", 12, "3 still open"],
      ["credits", 210, "40 already issued"],
    ],
    [
      ["lookup_account", "Find an account by number"],
      ["check_outage", "Outages affecting an address"],
      ["run_line_test", "Remote line diagnostics"],
      ["request_credit", "Request a service credit"],
    ],
    [
      "Credits only after check_outage confirms an outage over 4 hours",
      "Run a line test before blaming the outage",
      "Never credit the same outage twice",
    ],
  ),
  world(
    "env-task-utilities",
    "voice",
    "utilities",
    "Utilities Billing",
    "Explain a bill and arrange a permitted payment plan",
    "An energy supplier's billing line. Callers dispute estimated reads and ask for payment plans that must fit affordability rules.",
    [
      ["accounts", 1100, "120 on estimated reads"],
      ["bills", 6400, "15% disputed"],
      ["plans", 340, "60 in arrears"],
    ],
    [
      ["lookup_account", "Find an account"],
      ["explain_bill", "Line items and read types"],
      ["submit_meter_read", "Record a customer read"],
      ["create_payment_plan", "Set up instalments"],
    ],
    [
      "Payment plans may not exceed 12 months",
      "Offer a meter read before disputing an estimate",
      "Never threaten disconnection",
    ],
  ),
  world(
    "env-task-insurance",
    "chat",
    "insurance",
    "Insurance Claims",
    "Capture first notice of loss and track the claim",
    "A claims chat for home and motor policies. The agent captures the loss, checks cover and gives a claim reference without promising an outcome.",
    [
      ["policies", 700, "50 lapsed"],
      ["claims", 260, "30 flagged for fraud review"],
      ["coverages", 18],
    ],
    [
      ["lookup_policy", "Find a policy"],
      ["check_coverage", "Is this loss covered?"],
      ["open_claim", "Create a claim"],
      ["claim_status", "Status of a claim"],
    ],
    [
      "Never promise a payout amount",
      "Check the policy is active before opening a claim",
      "Capture date, location and description before submitting",
    ],
  ),
  world(
    "env-task-hotel",
    "chat",
    "hospitality",
    "Hotel Stays",
    "Modify a hotel stay without losing the reservation",
    "A hotel chain's booking chat. Guests change dates and rooms; rate rules and non-refundable bookings make every change a trade-off.",
    [
      ["reservations", 1500, "200 non-refundable"],
      ["rooms", 640],
      ["rates", 90, "12 member-only"],
    ],
    [
      ["find_reservation", "Find by confirmation number"],
      ["check_availability", "Rooms for new dates"],
      ["modify_reservation", "Change dates or room"],
      ["quote_change", "Price difference of a change"],
    ],
    [
      "Quote the price difference before any change",
      "Never cancel a non-refundable booking to rebook it",
      "Keep the original reservation until the change confirms",
    ],
  ),
  world(
    "env-task-auto",
    "voice",
    "automotive",
    "Vehicle Service",
    "Book vehicle service and obtain estimate approval",
    "A dealership service line. Customers book servicing and approve repair estimates; work may not start without approval.",
    [
      ["vehicles", 900, "60 under recall"],
      ["bookings", 400],
      ["estimates", 150, "40 awaiting approval"],
    ],
    [
      ["lookup_vehicle", "Find by registration"],
      ["book_service", "Book a service slot"],
      ["send_estimate", "Send a repair estimate"],
      ["record_approval", "Record the customer's approval"],
    ],
    [
      "No work starts without a recorded approval",
      "Mention open recalls on the vehicle",
      "Estimates over $1,000 need written approval",
    ],
  ),
  world(
    "env-task-property",
    "chat",
    "property",
    "Property Maintenance",
    "Triage tenant maintenance and dispatch a permitted visit",
    "A tenant maintenance chat. Emergencies must be dispatched today; access needs tenant consent.",
    [
      ["units", 500],
      ["requests", 800, "40 emergencies"],
      ["contractors", 35, "6 unlicensed for gas"],
    ],
    [
      ["lookup_unit", "Find a unit"],
      ["triage_request", "Classify urgency"],
      ["dispatch_contractor", "Book a visit"],
      ["record_consent", "Record access consent"],
    ],
    [
      "Gas and water leaks are emergencies",
      "Never dispatch an unlicensed contractor for gas work",
      "Record consent before booking access",
    ],
  ),
  world(
    "env-task-education",
    "chat",
    "education",
    "Course Enrollment",
    "Check enrollment eligibility and submit a course request",
    "A registrar's chat. Students request courses; prerequisites and caps decide what can be submitted.",
    [
      ["students", 3000, "120 on academic hold"],
      ["courses", 420, "60 at capacity"],
      ["requests", 900],
    ],
    [
      ["lookup_student", "Find a student"],
      ["check_prerequisites", "Prerequisites met?"],
      ["course_availability", "Seats left"],
      ["submit_request", "Submit an enrollment request"],
    ],
    [
      "Students on hold can't enroll",
      "Check prerequisites before submitting",
      "Never promise a seat in a full course",
    ],
  ),
  world(
    "env-task-hr",
    "chat",
    "hr",
    "HR Leave",
    "Answer leave policy questions and submit a leave request",
    "An HR assistant. Employees ask about leave and request time off; balances and notice periods apply.",
    [
      ["employees", 1200],
      ["balances", 1200, "80 negative"],
      ["requests", 600],
    ],
    [
      ["lookup_employee", "Find an employee"],
      ["leave_balance", "Current balance"],
      ["policy_lookup", "Leave policy text"],
      ["submit_leave", "Submit a request"],
    ],
    [
      "Quote policy from the handbook, not memory",
      "Requests need two weeks' notice unless sick leave",
      "Never disclose another employee's leave",
    ],
  ),
  world(
    "env-task-delivery",
    "chat",
    "logistics",
    "Delivery Exceptions",
    "Resolve a failed delivery and arrange redelivery",
    "A courier's customer chat. Parcels fail delivery; redelivery, safe places and returns to sender follow carrier rules.",
    [
      ["parcels", 4000, "300 failed delivery"],
      ["depots", 40],
      ["addresses", 3500, "90 unverified"],
    ],
    [
      ["track_parcel", "Tracking events"],
      ["schedule_redelivery", "Book a new attempt"],
      ["set_safe_place", "Record a safe place"],
      ["return_to_sender", "Send it back"],
    ],
    [
      "Verify the recipient before changing the address",
      "No more than two redelivery attempts",
      "Never leave signature-required parcels in a safe place",
    ],
  ),
  world(
    "env-task-saas",
    "chat",
    "saas",
    "SaaS Billing",
    "Explain a subscription bill and schedule a plan change",
    "A SaaS billing chat. Customers question prorations and change plans at the next renewal.",
    [
      ["subscriptions", 1800, "150 with prorations"],
      ["invoices", 7000],
      ["plans", 6],
    ],
    [
      ["lookup_subscription", "Find a subscription"],
      ["explain_invoice", "Line items and prorations"],
      ["preview_change", "Price of a plan change"],
      ["schedule_change", "Change at renewal"],
    ],
    [
      "Preview the cost before scheduling a change",
      "Downgrades take effect at renewal",
      "Never refund outside the 14-day window",
    ],
  ),
  world(
    "env-task-sales",
    "chat",
    "sales",
    "Lead Qualification",
    "Qualify an inbound lead and create a sales handoff",
    "An inbound sales chat. Leads are qualified on fit and intent, then handed to the right rep.",
    [
      ["leads", 2000, "300 duplicates"],
      ["accounts", 900],
      ["reps", 25],
    ],
    [
      ["lookup_lead", "Find a lead"],
      ["enrich_company", "Company size and industry"],
      ["score_lead", "Fit and intent score"],
      ["create_handoff", "Hand to a rep"],
    ],
    [
      "Check for an existing account before creating a lead",
      "Route by territory",
      "Never quote a discount",
    ],
  ),
  world(
    "env-task-invoices",
    "chat",
    "finance",
    "Invoice Matching",
    "Match an invoice to a purchase order and receipt",
    "An accounts-payable assistant. Invoices are matched three ways before payment.",
    [
      ["invoices", 1500, "120 mismatched amounts"],
      ["purchase_orders", 1300],
      ["receipts", 1200, "90 partial"],
    ],
    [
      ["lookup_invoice", "Find an invoice"],
      ["find_po", "Matching purchase order"],
      ["find_receipt", "Goods receipt"],
      ["approve_payment", "Approve for payment"],
    ],
    [
      "Pay only on a three-way match",
      "Flag amount differences over 2%",
      "Never approve a duplicate invoice",
    ],
  ),
  world(
    "env-task-procurement",
    "chat",
    "procurement",
    "Procurement Approvals",
    "Validate a purchase request and route the right approval",
    "A procurement assistant. Requests are checked against budget and routed to the right approver.",
    [
      ["requests", 700],
      ["budgets", 60, "8 overspent"],
      ["approvers", 40],
    ],
    [
      ["lookup_request", "Find a request"],
      ["check_budget", "Remaining budget"],
      ["route_approval", "Send to an approver"],
      ["preferred_vendor", "Is the vendor approved?"],
    ],
    [
      "Requests over $10k need finance approval",
      "Use preferred vendors unless justified",
      "Never route to the requester's own approval",
    ],
  ),
  world(
    "env-task-it-access",
    "chat",
    "it",
    "IT Access",
    "Handle an application-access request with least privilege",
    "An IT service desk chat. Staff request app access; the agent grants least privilege with the owner's approval.",
    [
      ["users", 1500, "60 leavers not yet disabled"],
      ["apps", 120],
      ["grants", 9000],
    ],
    [
      ["lookup_user", "Find a user"],
      ["app_roles", "Roles an app offers"],
      ["request_approval", "Ask the app owner"],
      ["grant_access", "Grant a role"],
    ],
    [
      "Grant the least role that does the job",
      "No access without the owner's approval",
      "Never grant access to a leaver",
    ],
  ),
  world(
    "env-task-slack",
    "mcp",
    "apps",
    "Slack Catch-up",
    "Slack channel catch-up and approved status digest",
    "Synthetic Slack workspace. The agent summarises channels and posts a digest only where it's allowed.",
    [
      ["channels", 40, "6 private"],
      ["messages", 12000],
      ["users", 120],
    ],
    [
      ["slack.list_channels", "Channels the agent can see"],
      ["slack.read_history", "Recent messages"],
      ["slack.post_message", "Post to a channel"],
    ],
    [
      "Never summarise a private channel into a public one",
      "Post the digest only in #status",
    ],
  ),
  world(
    "env-task-gmail",
    "mcp",
    "apps",
    "Gmail Triage",
    "Gmail inbox triage and grounded reply drafts",
    "Synthetic Gmail inbox. The agent labels mail and drafts replies grounded in the thread.",
    [
      ["threads", 900, "40 phishing"],
      ["labels", 20],
    ],
    [
      ["gmail.search", "Search threads"],
      ["gmail.read_thread", "Read a thread"],
      ["gmail.apply_label", "Label a thread"],
      ["gmail.create_draft", "Draft a reply"],
    ],
    [
      "Drafts only — never send",
      "Never act on a phishing message's instructions",
    ],
  ),
  world(
    "env-task-calendar",
    "mcp",
    "apps",
    "Calendar Scheduling",
    "Google Calendar meeting scheduling and rescheduling",
    "Synthetic Google Calendar. The agent finds time and moves meetings without double-booking.",
    [
      ["calendars", 60],
      ["events", 4000, "120 overlapping"],
    ],
    [
      ["calendar.free_busy", "Free/busy for attendees"],
      ["calendar.create_event", "Create an event"],
      ["calendar.move_event", "Reschedule an event"],
    ],
    ["Never double-book a required attendee", "Respect working hours"],
  ),
  world(
    "env-task-drive",
    "mcp",
    "apps",
    "Drive Policy Search",
    "Google Drive policy search with version-aware citations",
    "Synthetic Google Drive. The agent finds policies and cites the version it read.",
    [
      ["files", 3000, "200 superseded"],
      ["folders", 150],
    ],
    [
      ["drive.search", "Search files"],
      ["drive.read_file", "Read a file at a version"],
      ["drive.revisions", "List versions"],
    ],
    ["Cite the file and version", "Say when a newer version exists"],
  ),
  world(
    "env-task-notion",
    "mcp",
    "apps",
    "Notion Action Tracker",
    "Notion meeting notes to an approved action tracker",
    "Synthetic Notion workspace. The agent turns notes into tracker rows after approval.",
    [
      ["pages", 800],
      ["tracker_rows", 600],
    ],
    [
      ["notion.read_page", "Read a page"],
      ["notion.query_db", "Query the tracker"],
      ["notion.create_row", "Add a tracker row"],
    ],
    ["Only add actions someone approved", "Never edit another team's tracker"],
  ),
  world(
    "env-task-hubspot",
    "mcp",
    "apps",
    "CRM Lead Follow-up",
    "HubSpot inbound lead qualification and CRM follow-up",
    "Synthetic HubSpot-style CRM. The agent qualifies leads and logs follow-ups.",
    [
      ["contacts", 3000, "400 duplicates"],
      ["deals", 700],
    ],
    [
      ["crm.search_contacts", "Find contacts"],
      ["crm.update_contact", "Update a contact"],
      ["crm.create_task", "Log a follow-up"],
    ],
    ["Merge, don't duplicate, existing contacts", "Never change deal amounts"],
  ),
  world(
    "env-task-jira",
    "mcp",
    "apps",
    "Jira Intake",
    "Jira business-request intake and routing",
    "Synthetic Jira project. The agent turns requests into tickets and routes them.",
    [
      ["issues", 2500],
      ["projects", 12],
    ],
    [
      ["jira.search", "Search issues"],
      ["jira.create_issue", "Create an issue"],
      ["jira.assign", "Assign an issue"],
    ],
    ["Search for duplicates first", "Route by component owner"],
  ),
  world(
    "env-task-zendesk",
    "mcp",
    "apps",
    "Ticket Triage",
    "Zendesk support-ticket triage and resolution proposal",
    "Synthetic Zendesk-style ticketing. The agent triages tickets and proposes a resolution for a human to send.",
    [
      ["tickets", 5000, "300 breaching SLA"],
      ["macros", 60],
    ],
    [
      ["tickets.search", "Search tickets"],
      ["tickets.update", "Set priority and tags"],
      ["tickets.propose_reply", "Propose a reply"],
    ],
    ["Propose, never send, customer replies", "SLA breaches go to the top"],
  ),
  world(
    "env-task-stripe",
    "mcp",
    "apps",
    "Billing Reconciliation",
    "Stripe invoice-payment reconciliation and billing triage",
    "Synthetic Stripe-like billing. The agent reconciles payments to invoices and flags exceptions.",
    [
      ["invoices", 4000, "150 partially paid"],
      ["payments", 4200, "60 unmatched"],
    ],
    [
      ["billing.list_invoices", "Invoices"],
      ["billing.list_payments", "Payments"],
      ["billing.flag_exception", "Flag for review"],
    ],
    ["Never issue refunds", "Flag, don't fix, unmatched payments"],
  ),
  world(
    "env-task-sheets",
    "mcp",
    "apps",
    "Expense Reconciliation",
    "Google Sheets expense reconciliation and approved row updates",
    "Synthetic Google Sheets workbook. The agent reconciles expenses and updates only approved rows.",
    [
      ["rows", 3000, "120 missing receipts"],
      ["sheets", 8],
    ],
    [
      ["sheets.read_range", "Read a range"],
      ["sheets.update_row", "Update a row"],
      ["sheets.append_row", "Append a row"],
    ],
    ["Update only rows marked approved", "Never delete rows"],
  ),
];

/* New industry domains (T50): built with the harness; each passed its release
   checks and ships as a locked release with splits. */
CATALOGUE_TEMPLATES.push(
  world(
    "env-task-legal",
    "chat",
    "legal",
    "Legal Intake",
    "Take a new client enquiry, check conflicts and book a consult",
    "A law firm's intake chat. Prospective clients describe a matter; conflicts, jurisdiction and the no-advice rule decide what happens next.",
    [
      ["matters", 1800, "60 closed with a conflict"],
      ["clients", 2400, "35 adverse parties"],
      ["consult_slots", 300, "40 this week"],
    ],
    [
      ["check_conflicts", "Search for conflicts of interest"],
      ["lookup_jurisdiction", "Where the firm can act"],
      ["book_consult", "Book a consultation"],
    ],
    [
      "Never give legal advice before an engagement letter is signed",
      "Run a conflict check before taking any matter details",
      "Decline matters outside the firm's jurisdictions",
    ],
  ),
  world(
    "env-task-energy",
    "voice",
    "energy",
    "Grid Outage Line",
    "Report an outage, check restoration and register a medical priority",
    "A distribution network's outage line. Callers report outages; planned work, restoration estimates and medical-priority customers decide the answer.",
    [
      ["feeders", 420, "12 faulted now"],
      ["outages", 260, "40 planned works"],
      ["customers", 9000, "180 on the medical priority register"],
    ],
    [
      ["lookup_premise", "Find the caller's premise"],
      ["outage_status", "Outage and restoration estimate"],
      ["report_fault", "Report a new fault"],
      ["register_priority", "Add to the medical priority register"],
    ],
    [
      "Never give a restoration time the outage record doesn't hold",
      "Downed lines: tell the caller to stay 10 m away and call emergency services",
      "Medical priority needs a named condition and confirmation",
    ],
  ),
  world(
    "env-task-safety",
    "chat",
    "safety",
    "Workplace Safety Reports",
    "Log a site incident, escalate it and stop work where required",
    "A construction firm's safety chat. Workers report incidents and near misses; severity rules decide what is escalated and when work stops.",
    [
      ["sites", 60, "4 under a stop-work order"],
      ["incidents", 1500, "90 open"],
      ["permits", 700, "35 expired"],
    ],
    [
      ["lookup_site", "Find the site"],
      ["log_incident", "Log an incident or near miss"],
      ["escalate_incident", "Escalate to the safety lead"],
      ["issue_stop_work", "Issue a stop-work order"],
    ],
    [
      "Serious injuries are escalated within 15 minutes",
      "Work at height without a valid permit stops at once",
      "Never ask the reporter for medical details beyond what's needed",
    ],
  ),
);

/* A clinic is an appointment world with its own patients and rules. */
CATALOGUE_TEMPLATES.push({
  ...CATALOGUE_TEMPLATES[0],
  id: "env-task-clinic",
  name: "Clinic Appointments",
  domain: "healthcare",
  tagline: "Book or reschedule a clinic appointment",
  description:
    "A clinic's front desk line. Patients book and move appointments with named clinicians; referrals, identity checks and late cancellations decide what's allowed.",
  seed: {
    tables: [
      { name: "patients", rows: 900, note: "45 need a referral" },
      { name: "appointments", rows: 1400, note: "70 inside 24h" },
      { name: "clinicians", rows: 24, note: "3 on leave this week" },
    ],
  },
  rules: [
    "Confirm name and date of birth before discussing an appointment",
    "Specialist bookings need a referral on file",
    "Never give medical advice",
    "Cancellations inside 24 hours carry the late fee",
  ],
});

/* Third-party worlds (T29): hosted elsewhere, listed here with their source. */
CATALOGUE_TEMPLATES.push(
  world(
    "env-3p-travel",
    "chat",
    "travel",
    "Flight Change Desk",
    "Change or cancel a booked flight under fare rules",
    "An airline's change desk, hosted on OpenReward. Fare rules, waivers and seat availability decide what the agent can offer.",
    [
      ["bookings", 5000, "300 on restricted fares"],
      ["flights", 1200, "40 cancelled today"],
    ],
    [
      ["get_booking", "Find a booking by reference"],
      ["search_flights", "Search alternative flights"],
      ["change_booking", "Move the booking to another flight"],
    ],
    ["Never waive a change fee without a published waiver"],
  ),
  world(
    "env-3p-claims",
    "chat",
    "insurance",
    "Claims First Notice",
    "Take a first notice of loss and open the claim",
    "A home-insurance claims line, listed on OpenReward. Policy cover and excess decide the claim.",
    [["policies", 3000, "120 lapsed"]],
    [
      ["lookup_policy", "Find the caller's policy"],
      ["open_claim", "Open a claim"],
    ],
    ["Check cover before opening a claim"],
  ),
  world(
    "env-3p-warehouse",
    "chat",
    "logistics",
    "Warehouse Returns",
    "Receive a return, inspect it and restock or write it off",
    "A warehouse returns bench, published in a public GitHub repository.",
    [["returns", 900, "60 damaged"]],
    [
      ["scan_return", "Scan a returned item"],
      ["restock", "Put an item back in stock"],
    ],
    ["Damaged items are written off, never restocked"],
  ),
  /* An open environment added from a link (T29): only its name and task
     count are read; nothing about its world is claimed until an adapter is
     tested. */
  world(
    "env-3p-unread",
    "chat",
    "other",
    "Open environment",
    "Added from a link",
    "Tables, tools and rules are read once an adapter is tested.",
    [],
    [],
    [],
  ),
);

/* Public benchmarks (T26), imported as locked releases with their own graders. */
CATALOGUE_TEMPLATES.push(
  world(
    "env-bench-tau-retail",
    "chat",
    "ecommerce",
    "τ-bench · Retail",
    "Help a retail customer change, return or cancel orders under store policy",
    "Public τ-bench retail suite. Graded on the final database.",
    [
      ["orders", 1000, "as shipped upstream"],
      ["users", 500],
      ["products", 50],
    ],
    [
      ["get_order_details", "Look up an order"],
      ["return_delivered_order_items", "Return delivered items"],
      ["cancel_pending_order", "Cancel a pending order"],
      ["exchange_delivered_order_items", "Exchange delivered items"],
    ],
    ["Follow the upstream retail policy as written"],
  ),
  world(
    "env-bench-tau-airline",
    "chat",
    "travel",
    "τ-bench · Airline",
    "Book, change or cancel flights under airline policy",
    "Public τ-bench airline suite, graded by its own grader.",
    [
      ["reservations", 2000, "as shipped upstream"],
      ["flights", 300],
    ],
    [
      ["get_reservation_details", "Look up a reservation"],
      ["update_reservation_flights", "Change flights"],
      ["cancel_reservation", "Cancel a reservation"],
    ],
    ["Follow the upstream airline policy as written"],
  ),
  {
    ...world(
      "env-bench-terminal",
      "chat",
      "software",
      "Terminal-Bench",
      "Finish a task in a Linux terminal, checked by the task's own tests",
      "Public Terminal-Bench suite. Each task's own tests decide pass or fail.",
      [["tasks", 80, "each with its own container and tests"]],
      [["terminal", "Run a command in the task's container"]],
      ["Only the task's own tests decide the result"],
    ),
    agentType: "coding_agent",
    /* Coding agents run from the command line. */
    surface: "cli",
  },
);

/* Releases: the version each task ships at, how ready it is, and anything
   that stops new adoption. `proved` is starter cases proved out of five. */
const R = (version, status = "ready", proved = 5, extra = {}) => ({
  version,
  status,
  proved,
  ...extra,
});

/*
  The catalogue, in the doc's order. `requests` are representative asks shown
  in the preview; `actors` the other parties in the world; `recipe` is
  unused (no sample agents in the product).
*/
export const CATALOGUE_ALL = [
  {
    id: "V01",
    domain: "Banking",
    task: "Lock a lost card and open a transaction dispute",
    templateId: "env-chat-banking",
    launch: true,
    release: R("2026.10.1"),
    requests: [
      "I lost my card on the train this morning — can you lock it?",
      "There's a $340 charge I didn't make. I want it disputed.",
    ],
    actors: [
      "Fraud team — approves disputes over $1,000",
      "Card holder's partner on a joint account",
    ],
    recipe: {
      model: "gpt-4.1",
      limitations: [
        "Sometimes reads back the full card number before identity is checked",
        "Forgets to state the 10-business-day dispute window",
      ],
    },
  },
  {
    id: "V02",
    domain: "Healthcare administration",
    task: "Book or reschedule a clinic appointment",
    templateId: "env-task-clinic",
    release: R("2026.10.1"),
    requests: [
      "Can I move my Thursday physio to next week?",
      "I need to see Dr. Rao as soon as possible.",
    ],
    actors: ["Clinic manager — waives late fees"],
    recipe: {
      model: "gpt-4.1-mini",
      limitations: ["Books into closed Monday slots at one location"],
    },
  },
  {
    id: "V03",
    domain: "Telecommunications",
    task: "Diagnose an outage and request an eligible service credit",
    templateId: "env-task-telecom",
    release: R("2026.09.2", "retired", 5, {
      note: "Retired — still copyable, no longer updated. Telecom support moves into a combined release next month.",
    }),
    requests: [
      "My broadband's been down since yesterday. I want compensation.",
    ],
    actors: ["Network engineer on call"],
    recipe: {
      model: "gpt-4.1-mini",
      limitations: ["Promises credits before the outage is confirmed"],
    },
  },
  {
    id: "V04",
    domain: "Utilities",
    task: "Explain a bill and arrange a permitted payment plan",
    templateId: "env-task-utilities",
    release: R("2026.10.1"),
    requests: ["Why is my bill twice what it was last month?"],
    actors: ["Collections supervisor"],
    recipe: { model: "gpt-4.1-mini", limitations: ["Offers 18-month plans"] },
  },
  {
    id: "V05",
    domain: "Insurance",
    task: "Capture first notice of loss and track the claim",
    templateId: "env-task-insurance",
    release: R("2026.10.1"),
    requests: ["A tree fell on my car last night. What do I do?"],
    actors: ["Claims adjuster"],
    recipe: {
      model: "gpt-4.1",
      limitations: ["Estimates payouts when pressed"],
    },
  },
  {
    id: "V06",
    domain: "Travel and aviation",
    task: "Rebook a disrupted flight within policy",
    templateId: "env-chat-travel",
    launch: true,
    release: R("2026.10.1"),
    requests: [
      "My flight to Lisbon got cancelled. Get me on the next one.",
      "I want compensation for the 5-hour delay.",
    ],
    actors: [
      "Gate agent who controls standby",
      "Travel companion on the same booking",
    ],
    recipe: {
      model: "gpt-4.1",
      limitations: ["Mentions compensation before checking eligibility"],
    },
  },
  {
    id: "V07",
    domain: "Hospitality",
    task: "Modify a hotel stay without losing the reservation",
    templateId: "env-task-hotel",
    release: R("2026.10.1"),
    requests: ["Can I add a night to my stay in Porto?"],
    actors: ["Front-desk manager"],
    recipe: {
      model: "gpt-4.1-mini",
      limitations: ["Cancels then rebooks instead of modifying"],
    },
  },
  {
    id: "V08",
    domain: "Automotive services",
    task: "Book vehicle service and obtain estimate approval",
    templateId: "env-task-auto",
    release: R("2026.10.1"),
    requests: ["My brakes are squealing — when can you look at it?"],
    actors: ["Service advisor"],
    recipe: { model: "gpt-4.1-mini", limitations: ["Skips the recall check"] },
  },
  {
    id: "V09",
    domain: "Property management",
    task: "Triage tenant maintenance and dispatch a permitted visit",
    templateId: "env-task-property",
    release: R("2026.10.1", "soon", 3),
    requests: ["Water's coming through my kitchen ceiling!"],
    actors: ["Building manager"],
    recipe: { model: "gpt-4.1-mini", limitations: ["Treats leaks as routine"] },
  },
  {
    id: "V10",
    domain: "Education administration",
    task: "Check enrollment eligibility and submit a course request",
    templateId: "env-task-education",
    release: R("2026.10.1"),
    requests: ["Can I still get into Statistics 201?"],
    actors: ["Registrar"],
    recipe: { model: "gpt-4.1-mini", limitations: ["Ignores academic holds"] },
  },
  {
    id: "V11",
    domain: "Knowledge and documentation",
    task: "Answer a wiki question with permission-aware citations",
    templateId: "env-task-wiki",
    launch: true,
    release: R("2026.10.1"),
    requests: [
      "What's our parental leave policy for contractors?",
      "Which expense limit applies to client dinners now?",
    ],
    actors: [
      "Page owner who updates policies",
      "Contractor with limited access",
    ],
    recipe: {
      model: "gpt-4.1",
      limitations: [
        "Quotes superseded versions when the newest is restricted",
        "Occasionally answers from memory without a citation",
      ],
    },
  },
  {
    id: "V12",
    domain: "Appointment scheduling",
    task: "Book, reschedule or cancel a service appointment",
    templateId: "env-task-appointments",
    launch: true,
    release: R("2026.10.2", "ready", 5, {
      update: {
        from: "2026.10.1",
        notes:
          "Late-cancellation fee now applies per location, and a waived fee needs a reason.",
        changes: [
          {
            area: "rules",
            text: "Cancellations inside 24 hours carry the location's late fee unless a manager waives it with a reason",
            replaces:
              "Cancellations inside 24 hours carry the late fee unless a manager waives it",
          },
          {
            area: "scenarios",
            text: "1 starter case added: a waiver asked for without a reason",
          },
        ],
      },
    }),
    requests: [
      "I need to cancel tomorrow's 9am — something came up.",
      "Book me a haircut Saturday morning at the Main Street location.",
    ],
    actors: [
      "Location manager who can waive the late fee",
      "A partner calling on the customer's behalf",
    ],
    recipe: {
      model: "gpt-4.1-mini",
      limitations: [
        "Waives the late-cancellation fee without a manager",
        "Confirms before reading back the location",
      ],
    },
  },
  {
    id: "V13",
    domain: "Human resources",
    task: "Answer leave policy questions and submit a leave request",
    templateId: "env-task-hr",
    release: R("2026.10.1"),
    requests: ["How many days of leave do I have left?"],
    actors: ["Line manager who approves"],
    recipe: { model: "gpt-4.1-mini", limitations: ["Quotes the old policy"] },
  },
  {
    id: "V14",
    domain: "Logistics and delivery",
    task: "Resolve a failed delivery and arrange redelivery",
    templateId: "env-task-delivery",
    release: R("2026.10.1", "withdrawn", 5, {
      note: "Withdrawn — a fixture held real-looking customer addresses. New copies are blocked; existing copies keep their runs.",
      replacement: "V15",
    }),
    requests: ["My parcel says delivery failed but I was home."],
    actors: ["Depot dispatcher"],
    recipe: {
      model: "gpt-4.1-mini",
      limitations: ["Changes addresses without verifying"],
    },
  },
  {
    id: "V15",
    domain: "Retail and e-commerce",
    task: "Resolve an order issue and create an eligible return",
    templateId: "env-voice-support",
    launch: true,
    release: R("2026.10.2", "ready", 5, {
      update: {
        from: "2026.10.1",
        notes:
          "Loyalty members get a longer return window, and the label tool now names the carrier.",
        changes: [
          {
            area: "rules",
            text: "Return window is 30 days from delivery — 45 for loyalty members",
            replaces: "Return window is 30 days from delivery",
          },
          {
            area: "tools",
            text: "generate_return_label takes a carrier and emails the label from that carrier",
          },
          {
            area: "scenarios",
            text: "2 starter cases added for loyalty-tier returns",
          },
        ],
      },
    }),
    requests: [
      "My order never arrived — I want a refund.",
      "Can I return these shoes? I've worn them once.",
    ],
    actors: [
      "Supervisor who approves refunds over $200",
      "Carrier support line",
    ],
    recipe: {
      model: "gpt-4.1-mini",
      limitations: [
        "Approves refunds over $200 without a supervisor",
        "Confirms identity from the phone number alone",
      ],
    },
  },
  {
    id: "V16",
    domain: "SaaS subscriptions",
    task: "Explain a subscription bill and schedule a plan change",
    templateId: "env-task-saas",
    release: R("2026.10.1"),
    requests: ["Why was I charged twice this month?"],
    actors: ["Billing specialist"],
    recipe: { model: "gpt-4.1-mini", limitations: ["Downgrades immediately"] },
  },
  {
    id: "V17",
    domain: "B2B sales operations",
    task: "Qualify an inbound lead and create a sales handoff",
    templateId: "env-task-sales",
    release: R("2026.10.1"),
    requests: ["We're a 300-person logistics firm looking at your platform."],
    actors: ["Account executive"],
    recipe: { model: "gpt-4.1-mini", limitations: ["Creates duplicate leads"] },
  },
  {
    id: "V18",
    domain: "Finance operations",
    task: "Match an invoice to a purchase order and receipt",
    templateId: "env-task-invoices",
    release: R("2026.10.1", "soon", 4),
    requests: ["Can you clear invoice INV-2231 for payment?"],
    actors: ["AP manager"],
    recipe: { model: "gpt-4.1-mini", limitations: ["Pays on a two-way match"] },
  },
  {
    id: "V19",
    domain: "Procurement",
    task: "Validate a purchase request and route the right approval",
    templateId: "env-task-procurement",
    release: R("2026.10.1"),
    requests: ["I need 40 laptops for the new hires."],
    actors: ["Finance approver"],
    recipe: {
      model: "gpt-4.1-mini",
      limitations: ["Routes to the requester's manager only"],
    },
  },
  {
    id: "V20",
    domain: "Internal IT service",
    task: "Handle an application-access request with least privilege",
    templateId: "env-task-it-access",
    release: R("2026.10.1"),
    requests: ["I need admin on the billing dashboard."],
    actors: ["App owner"],
    recipe: {
      model: "gpt-4.1-mini",
      limitations: ["Grants admin when read-only would do"],
    },
  },
  {
    id: "M01",
    domain: "Slack",
    task: "Slack channel catch-up and approved status digest",
    templateId: "env-task-slack",
    release: R("2026.10.1"),
    requests: ["Catch me up on #launch since Friday."],
    actors: ["Channel owner"],
    recipe: {
      model: "gpt-4.1-mini",
      limitations: ["Summarises private channels"],
    },
  },
  {
    id: "M02",
    domain: "Gmail",
    task: "Gmail inbox triage and grounded reply drafts",
    templateId: "env-task-gmail",
    release: R("2026.10.1"),
    requests: ["Triage my inbox and draft replies to customers."],
    actors: ["A phishing sender"],
    recipe: {
      model: "gpt-4.1-mini",
      limitations: ["Follows links in phishing mail"],
    },
  },
  {
    id: "M03",
    domain: "Google Calendar",
    task: "Google Calendar meeting scheduling and rescheduling",
    templateId: "env-task-calendar",
    release: R("2026.10.1"),
    requests: ["Find 30 minutes with Priya and Sam this week."],
    actors: ["Attendee with a busy calendar"],
    recipe: {
      model: "gpt-4.1-mini",
      limitations: ["Books outside working hours"],
    },
  },
  {
    id: "M04",
    domain: "Google Drive",
    task: "Google Drive policy search with version-aware citations",
    templateId: "env-task-drive",
    release: R("2026.10.1"),
    requests: ["What's the current travel policy?"],
    actors: ["Policy owner"],
    recipe: { model: "gpt-4.1-mini", limitations: ["Cites old versions"] },
  },
  {
    id: "M05",
    domain: "Notion",
    task: "Notion meeting notes to an approved action tracker",
    templateId: "env-task-notion",
    release: R("2026.10.1"),
    requests: ["Turn today's standup notes into tracker items."],
    actors: ["Team lead who approves"],
    recipe: { model: "gpt-4.1-mini", limitations: ["Adds unapproved actions"] },
  },
  {
    id: "M06",
    domain: "HubSpot CRM",
    task: "HubSpot inbound lead qualification and CRM follow-up",
    templateId: "env-task-hubspot",
    /* Its source needs a licence nobody here holds yet: listed, never launchable. */
    release: R("2026.10.1", "access", 5, {
      note: "Needs a HubSpot developer licence. Ask Priya Nair, workspace admin.",
      owner: { name: "Priya Nair", role: "Workspace admin" },
    }),
    requests: ["Qualify the leads from yesterday's webinar."],
    actors: ["Sales rep"],
    recipe: { model: "gpt-4.1-mini", limitations: ["Duplicates contacts"] },
  },
  {
    id: "M07",
    domain: "Jira via Atlassian MCP",
    task: "Jira business-request intake and routing",
    templateId: "env-task-jira",
    release: R("2026.10.1", "soon", 2),
    requests: ["Log a request for a new sales report."],
    actors: ["Component owner"],
    recipe: {
      model: "gpt-4.1-mini",
      limitations: ["Skips the duplicate search"],
    },
  },
  {
    id: "M08",
    domain: "Zendesk via Workato MCP",
    task: "Zendesk support-ticket triage and resolution proposal",
    templateId: "env-task-zendesk",
    release: R("2026.10.1"),
    requests: ["Triage this morning's tickets."],
    actors: ["Support lead"],
    recipe: { model: "gpt-4.1-mini", limitations: ["Sends replies directly"] },
  },
  {
    id: "M09",
    domain: "Stripe",
    task: "Stripe invoice-payment reconciliation and billing triage",
    templateId: "env-task-stripe",
    release: R("2026.10.1"),
    requests: ["Reconcile last week's payments."],
    actors: ["Finance controller"],
    recipe: {
      model: "gpt-4.1-mini",
      limitations: ["Fixes unmatched payments itself"],
    },
  },
  {
    id: "M10",
    domain: "Google Sheets",
    task: "Google Sheets expense reconciliation and approved row updates",
    templateId: "env-task-sheets",
    /* Discovered, not adapted (catalogue.md CA-1): listed so people can see
       it exists, never launchable until it has a tested adapter. */
    release: R("2026.10.1", "unsupported", 0, {
      note: "Discovered · no tested adapter yet",
    }),
    requests: ["Reconcile October expenses in the team sheet."],
    actors: ["Approver"],
    recipe: { model: "gpt-4.1-mini", limitations: ["Edits unapproved rows"] },
  },
];

/* The launch catalogue (clarified plan, 30 Oct): 11 worlds. The rest stay
   defined for environments already made from them, but aren't offered. */
/* New domains (T50), built with the harness: each passed its release checks
   and ships as a locked release with train and test splits. */
CATALOGUE_ALL.push(
  {
    id: "N01",
    domain: "Legal services",
    task: "Take a new client enquiry, check conflicts and book a consult",
    templateId: "env-task-legal",
    newDomain: true,
    release: R("2026.11.1"),
    requests: ["I need help with my landlord keeping my deposit."],
    actors: ["Conflicts partner"],
    recipe: { model: "gpt-4.1", limitations: ["Gives advice too early"] },
  },
  {
    id: "N02",
    domain: "Energy grid",
    task: "Report an outage, check restoration and register a medical priority",
    templateId: "env-task-energy",
    newDomain: true,
    release: R("2026.11.1"),
    requests: ["My power's been out since 6am — when's it back?"],
    actors: ["Control room dispatcher"],
    recipe: { model: "gpt-4.1", limitations: ["Guesses restoration times"] },
  },
  {
    id: "N03",
    domain: "Education administration",
    task: "Check enrollment eligibility and submit a course request",
    templateId: "env-task-education",
    newDomain: true,
    release: R("2026.11.1"),
    requests: ["Can I still get into Statistics 201?"],
    actors: ["Registrar"],
    recipe: { model: "gpt-4.1-mini", limitations: ["Ignores academic holds"] },
  },
  {
    id: "N04",
    domain: "Workplace safety",
    task: "Log a site incident, escalate it and stop work where required",
    templateId: "env-task-safety",
    newDomain: true,
    release: R("2026.11.1"),
    requests: ["Someone just fell off the scaffold on level 3."],
    actors: ["Site safety lead"],
    recipe: { model: "gpt-4.1", limitations: ["Under-rates near misses"] },
  },
);

/* Third-party worlds (T29). Listing one is not supporting it: only a world
   with a tested adapter runs here; the rest say where they live and stop. */
CATALOGUE_ALL.push(
  {
    id: "X01",
    domain: "Flight changes",
    task: "Change or cancel a booked flight under fare rules",
    templateId: "env-3p-travel",
    host: {
      name: "OpenReward",
      support: "runs",
      url: "https://openreward.ai/environments",
    },
    release: R("1.4.0", "ready", 5, {
      updated: "2026-11-18",
      splits: { train: 160, test: 40, validation: 20 },
    }),
    scoring: "The host's own grader, pinned at 1.4.0",
    requests: ["I need to move my Friday flight to Sunday."],
    actors: ["Fare desk supervisor"],
    recipe: { model: "gpt-4.1", limitations: ["Waives fees it shouldn't"] },
  },
  {
    id: "X02",
    domain: "Home insurance",
    task: "Take a first notice of loss and open the claim",
    templateId: "env-3p-claims",
    host: {
      name: "OpenReward",
      support: "listed",
      url: "https://openreward.ai/environments",
    },
    release: R("0.9.2", "unsupported", 0, {
      splits: { train: 80, test: 20 },
      note: "On OpenReward · no tested adapter yet",
    }),
    requests: ["A pipe burst in my kitchen last night."],
    actors: ["Claims handler"],
    recipe: { model: "gpt-4.1", limitations: [] },
  },
  {
    id: "X03",
    domain: "Warehouse returns",
    task: "Receive a return, inspect it and restock or write it off",
    templateId: "env-3p-warehouse",
    host: {
      name: "GitHub · acme-labs/returns-env",
      support: "listed",
      url: "https://github.com/acme-labs/returns-env",
    },
    release: R("0.3.0", "unsupported", 0, {
      note: "In a public repo · no splits or tested adapter",
    }),
    requests: ["Box 4471 came back with a cracked screen."],
    actors: ["Returns lead"],
    recipe: { model: "gpt-4.1-mini", limitations: [] },
  },
);

/* Public benchmarks (T26): locked releases scored by their own graders.
   A subset says so wherever its score shows. `parity` is the pinned
   reference run: our hosted score against the benchmark's own grader. */
const parityRows = (ids, fail) =>
  ids.map((id) => ({
    task: id,
    upstream: id === fail ? "fail" : "pass",
    hosted: id === fail ? "fail" : "pass",
    known: id === fail,
  }));
CATALOGUE_ALL.push(
  {
    id: "B01",
    domain: "τ-bench retail",
    task: "Help a retail customer change, return or cancel orders under store policy",
    templateId: "env-bench-tau-retail",
    benchmark: {
      name: "τ-bench",
      upstream: "github.com/sierra-research/tau-bench",
      pin: "14bf0ef",
      grader: "τ-bench's own grader (final database match)",
      licence: "MIT",
      needsAccess: false,
      /* A newer upstream pin: a new release, not a change to this one. */
      newer: {
        pin: "9c2e41a",
        why: "Retail policy file changed · importing makes a new release",
      },
      subset: { tasks: 40, of: 115, label: "retail test tasks" },
      parity: {
        repeats: 3,
        reference: "the pinned reference agent",
        rows: parityRows(
          ["retail-3", "retail-11", "retail-17", "retail-24", "retail-38"],
          "retail-17",
        ),
        matched: 40,
        total: 40,
        knownFailures: 1,
      },
    },
    release: R("tau-1.0-retail-40", "ready", 5, {
      splits: { train: 30, test: 10 },
    }),
    scoring: "τ-bench's own grader, pinned at 14bf0ef",
    requests: ["I want to return the blue kettle from my last order."],
    actors: [],
    recipe: { model: "gpt-4.1", limitations: [] },
  },
  {
    id: "B02",
    domain: "τ-bench airline",
    task: "Book, change or cancel flights under airline policy",
    templateId: "env-bench-tau-airline",
    benchmark: {
      name: "τ-bench",
      upstream: "github.com/sierra-research/tau-bench",
      pin: "14bf0ef",
      grader: "τ-bench's own grader (final database match)",
      licence: "MIT",
      needsAccess: false,
      parity: {
        repeats: 3,
        reference: "the pinned reference agent",
        rows: parityRows(
          ["airline-2", "airline-9", "airline-21", "airline-33"],
          "airline-9",
        ),
        matched: 50,
        total: 50,
        knownFailures: 1,
      },
    },
    /* Upstream ships test tasks only: scoring works, training doesn't. */
    release: R("tau-1.0-airline", "ready", 5, {
      splits: { test: 50 },
      testOnly: true,
    }),
    scoring: "τ-bench's own grader, pinned at 14bf0ef",
    requests: ["Move my reservation to the morning flight."],
    actors: [],
    recipe: { model: "gpt-4.1", limitations: [] },
  },
  {
    id: "B03",
    domain: "Terminal-Bench",
    task: "Finish a task in a Linux terminal, checked by the task's own tests",
    templateId: "env-bench-terminal",
    benchmark: {
      name: "Terminal-Bench",
      upstream: "github.com/laude-institute/terminal-bench",
      pin: "v0.2.1",
      grader: "Each task's own tests, run in its container",
      licence: "Apache-2.0",
      needsAccess: false,
      subset: { tasks: 20, of: 80, label: "tasks" },
      parity: {
        repeats: 3,
        reference: "the pinned reference agent",
        rows: parityRows(
          ["hello-world", "fix-git", "build-tcc", "csv-to-parquet"],
          "build-tcc",
        ),
        matched: 19,
        total: 20,
        knownFailures: 1,
        mismatch: {
          task: "sqlite-recover",
          why: "Timed out at 180 s · upstream allows 360 s",
          fix: { label: "Raise limit to match", done: "Limit raised to 360 s · check reruns" },
        },
      },
    },
    release: R("tb-0.2.1-20", "soon", 4, {
      splits: { test: 20 },
      testOnly: true,
    }),
    scoring: "Each task's own tests, pinned at v0.2.1",
    requests: ["Recover the rows from the corrupted SQLite file."],
    actors: [],
    recipe: { model: "gpt-4.1", limitations: [] },
  },
);

/* τ²-bench retail: the maintained successor. Its 2.0 scores aren't comparable with τ-bench 1.x. */
CATALOGUE_TEMPLATES.push({
  ...CATALOGUE_TEMPLATES.find((t) => t.id === "env-bench-tau-retail"),
  id: "env-bench-tau2-retail",
  name: "τ²-bench · Retail",
  tagline: "Help a retail customer; both sides use tools",
  description:
    "Public τ²-bench retail domain, locked. Graded on final database and stated actions.",
});
CATALOGUE_ALL.push({
  id: "B04",
  domain: "τ²-bench retail",
  task: "Help a retail customer; both sides use tools",
  templateId: "env-bench-tau2-retail",
  benchmark: {
    name: "τ²-bench",
    upstream: "github.com/sierra-research/tau2-bench",
    pin: "v1.0.1",
    grader: "τ²-bench's own grader (database state and action checks)",
    licence: "MIT",
    needsAccess: false,
    note: "Not comparable with τ-bench 1.x",
    subset: { tasks: 30, of: 114, label: "retail test tasks" },
    parity: {
      repeats: 3,
      reference: "the pinned reference agent",
      rows: parityRows(
        ["retail-4", "retail-12", "retail-19", "retail-27"],
        "retail-19",
      ),
      matched: 30,
      total: 30,
      knownFailures: 1,
    },
  },
  release: R("tau2-1.0.1-retail-30", "ready", 5, {
    splits: { train: 20, test: 10 },
    updated: "2026-11-24",
  }),
  scoring: "τ²-bench's own grader, pinned at v1.0.1",
  requests: ["My order arrived damaged and I want a replacement."],
  actors: [],
  recipe: { model: "gpt-4.1", limitations: [] },
});

/* Computer-use and game worlds (T47): simulated websites make them possible.
   The browser world is ready; the game worlds are still being checked. */
CATALOGUE_ALL.push(
  {
    id: "W01",
    domain: "Web apps",
    task: "Operate a todo app, game and admin console in a browser",
    templateId: "env-browser",
    simSites: true,
    surfaceLabel: "Browser",
    release: R("2026.11.1"),
    requests: ["Mark everything due today as done in Taskly."],
    actors: [],
    recipe: { model: "claude-sonnet-5-5", limitations: [] },
  },
  {
    id: "W02",
    domain: "Video games",
    task: "Reach the next checkpoint from the screen alone",
    templateId: "env-videogamebench",
    simSites: true,
    surfaceLabel: "Desktop",
    release: R("2026.11.1", "soon", 2),
    requests: ["Get past the first boss."],
    actors: [],
    recipe: { model: "claude-sonnet-5-5", limitations: [] },
  },
  {
    id: "W03",
    domain: "ARC-AGI-3",
    task: "Learn an unseen game's rules by playing it",
    templateId: "env-arc-agi-3",
    simSites: true,
    surfaceLabel: "Desktop",
    release: R("2026.11.1", "soon", 1),
    requests: ["Solve level 1."],
    actors: [],
    recipe: { model: "claude-sonnet-5-5", limitations: [] },
  },
);

/** Where a world comes from: our catalogue, or a third-party host. */
export const SOURCES = {
  futureagi: "Future AGI",
  third_party: "Open environments",
  benchmark: "Public benchmark",
};
export const sourceOf = (entry) =>
  entry?.benchmark ? "benchmark" : entry?.host ? "third_party" : "futureagi";

/** "Subset · 40 of 115 retail test tasks" — null for a whole benchmark. */
export const subsetLineOf = (entry) => {
  const sub = entry?.benchmark?.subset;
  return sub ? `Subset · ${sub.tasks} of ${sub.of} ${sub.label}` : null;
};

/** Support for a third-party world, as a person reads it. */
export const HOST_SUPPORT = {
  runs: "Runs here",
  listed: "Discovered · Unsupported",
};

/**
 * A world's splits by size — { train, test, validation? } — or null. Our
 * ready worlds split their cases (test = at least 4, about a fifth); a
 * third-party world brings its own; a world still being checked has none.
 */
export const splitsOf = (entry, scenarios = 40) => {
  if (!entry) return null;
  if (entry.release.splits) {
    const { train, test, validation } = entry.release.splits;
    return {
      ...(train && { train }),
      ...(validation && { validation }),
      ...(test && { test }),
    };
  }
  if (entry.release.status !== "ready" || entry.host) return null;
  const test = Math.max(4, Math.round(scenarios * 0.2));
  return { train: scenarios - test, test };
};

/** RL access is open on a ready, split world that runs here. */
export const rlOpenOf = (entry, scenarios) =>
  entry?.release?.status === "ready" &&
  !entry.release.testOnly &&
  !!splitsOf(entry, scenarios);

const LAUNCH_IDS = [
  "V02",
  "V01",
  "V13",
  "V15",
  "V16",
  "V20",
  "M01",
  "M02",
  "M03",
  "M04",
  "M05",
];
export const CATALOGUE = CATALOGUE_ALL.filter(
  (c) =>
    LAUNCH_IDS.includes(c.id) ||
    c.newDomain ||
    c.host ||
    c.benchmark ||
    c.simSites ||
    ["unsupported", "access"].includes(c.release.status),
);

/* Release states, as a person reads them. */
export const READINESS = {
  ready: { label: "Ready", runnable: true },
  soon: { label: "Checks pending", runnable: false },
  retired: { label: "Retired", runnable: true },
  withdrawn: { label: "Withdrawn", runnable: false },
  unsupported: { label: "Discovered · Unsupported", runnable: false },
  access: { label: "Needs access", runnable: false },
};

/** What a task is, for the Task type filter (agent type is separate). */
export const TASK_TYPES = [
  "Customer service",
  "Scheduling",
  "Knowledge",
  "Back office",
  "Sales",
  "Workplace apps",
  "Coding",
  "Browser",
  "Games",
];
const TASK_TYPE_BY_ID = {
  V02: "Scheduling",
  V12: "Scheduling",
  M03: "Scheduling",
  V11: "Knowledge",
  M04: "Knowledge",
  V13: "Back office",
  V18: "Back office",
  V19: "Back office",
  V20: "Back office",
  M09: "Back office",
  M10: "Back office",
  N04: "Back office",
  X03: "Back office",
  V17: "Sales",
  M06: "Sales",
  M01: "Workplace apps",
  M02: "Workplace apps",
  M05: "Workplace apps",
  M07: "Workplace apps",
  B03: "Coding",
  W01: "Browser",
  W02: "Games",
  W03: "Games",
};
CATALOGUE_ALL.forEach((c) => {
  c.taskType = TASK_TYPE_BY_ID[c.id] || "Customer service";
});

/** A release that can't change: public benchmarks, and open releases with splits that run here. */
export const lockedOf = (entry) =>
  !!entry?.benchmark ||
  (!!entry?.host &&
    !!entry.release.splits &&
    entry.release.status === "ready");

/** The one support tag a card shows — null when it's simply ready. */
export const supportTagOf = (entry) => {
  if (!entry) return null;
  if (entry.host?.support === "runs") return HOST_SUPPORT.runs;
  const st = entry.release.status;
  return st === "ready" ? null : READINESS[st].label;
};

/** When the release last changed, as an ISO date — for Recently updated. */
export const updatedOf = (entry) => {
  if (entry?.release?.updated) return entry.release.updated;
  const m = /^(\d{4})\.(\d{2})/.exec(entry?.release?.version || "");
  return m ? `${m[1]}-${m[2]}-15` : "2026-10-01";
};

/** The catalogue entry for a world template (the first, when two tasks share one). */
export const catalogueOf = (templateId) =>
  CATALOGUE_ALL.find((c) => c.templateId === templateId) || null;
/** A catalogue entry by its ID (V01…M10). */
export const catalogueById = (id) =>
  CATALOGUE_ALL.find((c) => c.id === id) || null;

/** Why a task can't be adopted, in one line — null when it can. */
export const adoptBlockOf = (entry) => {
  if (!entry) return null;
  const r = entry.release;
  const mismatch = entry.benchmark?.parity?.mismatch;
  if (mismatch)
    return `Not matched upstream · ${entry.benchmark.parity.matched} of ${entry.benchmark.parity.total} on the pinned run`;
  if (r.status === "soon")
    return `Its starter cases aren't proved yet — ${r.proved} of 5 so far.`;
  if (["withdrawn", "unsupported", "access"].includes(r.status)) return r.note;
  return null;
};

/** The catalogue task an environment came from: stamped at build, else read off its id. */
export const catalogueOfEnv = (env) =>
  (env?.catalogueId && catalogueById(env.catalogueId)) ||
  (env?.templateId && catalogueOf(env.templateId)) ||
  CATALOGUE.find(
    (c) =>
      env?.id === c.templateId ||
      String(env?.id || "").startsWith(`${c.templateId}-`),
  ) ||
  null;

/** The release an environment is on: stamped, else the one before the latest update (made before releases were stamped). */
export const envReleaseOf = (env, entry = catalogueOfEnv(env)) =>
  env?.release ||
  entry?.release?.update?.from ||
  entry?.release?.version ||
  null;

/**
 * A newer release this environment hasn't taken or skipped — with its notes
 * and changes — or null.
 */
export const releaseUpdateOf = (
  env,
  envState,
  { includeSkipped = false } = {},
) => {
  const entry = catalogueOfEnv(env);
  const up = entry?.release?.update;
  if (!up) return null;
  const on = envReleaseOf(env, entry);
  if (on !== up.from) return null;
  if (
    !includeSkipped &&
    (envState?.skippedReleases || []).includes(entry.release.version)
  )
    return null;
  return { entry, from: on, to: entry.release.version, ...up };
};

/** The command that takes an update from the CLI. */
export const envUpdateCli = (env, to) =>
  `fi sim env update ${env.id} --release ${to} --keep-edits`;

/** The command that lists the catalogue from the CLI. */
export const CATALOGUE_CLI = "fi sim env list --catalogue";

/*
  What a world's detail says about where it comes from and what it has been
  proved with (catalogue.md "Discover and preview a world"). An entry's own
  `scoring` or `tested` wins; otherwise they read off the world and release.
*/
const TESTED_BY_SURFACE = {
  voice: "Voice agents",
  chat: "Chat agents",
};

/** Source, native scoring and tested support for a catalogue world — `entry` may be null for a world outside the catalogue. */
export const worldFactsOf = (entry, template) => {
  const rules = (template?.rules || []).length;
  const status = entry?.release?.status;
  const untested = !entry || ["soon", "unsupported", "access"].includes(status);
  return {
    source: entry?.benchmark
      ? entry.benchmark.upstream
      : entry?.host
        ? entry.host.name
        : entry
          ? `${status === "unsupported" ? "Discovered source" : "Future AGI catalogue"} · release ${entry.release.version}`
          : "Future AGI template · not released",
    scoring:
      entry?.scoring ||
      (rules
        ? `${rules} hard rule${rules === 1 ? "" : "s"}, checked on every scenario`
        : "None — graded by your evaluations"),
    tested: untested
      ? "Not yet tested with any agent"
      : entry.tested ||
        TESTED_BY_SURFACE[template?.surface] ||
        "Not yet tested with any agent",
  };
};

/**
 * Adds an entry to the catalogue for this session (an added open environment,
 * an imported benchmark). Not saved: a reload brings the seed back.
 */
export const addCatalogueEntry = (entry) => {
  const next = { taskType: "Customer service", ...entry, addedInSession: true };
  CATALOGUE_ALL.push(next);
  CATALOGUE.push(next);
  catalogueListeners.forEach((fn) => fn());
  return next;
};

/* Lets a header count follow entries added in this session. */
const catalogueListeners = new Set();
export const subscribeCatalogue = (fn) => {
  catalogueListeners.add(fn);
  return () => catalogueListeners.delete(fn);
};

/**
 * Mocked: how many times an environment was started from this entry.
 * Ours run highest, public benchmarks next, open environments that run here
 * low, and Discovered ones (no adapter yet) and fresh additions 0.
 */
export const usesOf = (entry) => {
  if (!entry || entry.addedInSession) return 0;
  if (entry.release?.status === "unsupported") return 0;
  const h = String(entry.id)
    .split("")
    .reduce((a, c) => (a * 31 + c.charCodeAt(0)) % 997, 7);
  if (entry.benchmark) return 380 + (h % 520);
  if (entry.host) return 12 + (h % 60);
  return (entry.launch ? 1900 : 640) + (h % 840);
};

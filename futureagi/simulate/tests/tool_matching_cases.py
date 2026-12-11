"""A labelled set of agents for three ready worlds, to measure how well a fit pairs an agent's
tools with a world's (`harness_tool_matching`). The world tools are the ready worlds' own
(retail, banking, appointment_booking in agent-learning-kit); each agent is one a customer could
connect, and `truth` is the world tool → agent tool pairing a careful reviewer would make. A world
tool not in `truth` has no agent tool that does its job.

The cases cover a complete agent, partial ones, renamed tools and arguments, argument
differences (missing required arguments, other types), decoys that read alike but do something
else, a coarse tool that does two of the world's jobs, and an agent with nothing in common.
"""

import json
from pathlib import Path

WORLDS = json.loads(
    (
        Path(__file__).parent / "fixtures" / "tool_matching" / "world_tools.json"
    ).read_text()
)


def T(name, description, required=(), **optional):
    """An agent tool: `required` and `optional` name its arguments, each a JSON type or a
    (type, description) pair."""
    properties = {}
    for argument, spec in [*((r, "string") for r in required), *optional.items()]:
        kind, about = spec if isinstance(spec, tuple) else (spec, "")
        properties[argument] = {
            "type": kind,
            **({"description": about} if about else {}),
        }
    return {
        "name": name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": properties,
            "required": list(required),
        },
    }


def _typed(tool, **types):
    for argument, kind in types.items():
        tool["parameters"]["properties"][argument]["type"] = kind
    return tool


CASES = [
    # --- retail -------------------------------------------------------------------------------
    {
        "id": "retail-complete-camel",
        "world": "retail",
        "kind": "complete (renamed case)",
        "tools": [
            T(
                "verifyOrderOwner",
                "Check the customer owns the order.",
                ["orderId", "postalCode"],
                email="string",
            ),
            T("getOrder", "Order details.", ["orderId"]),
            T("getProduct", "Product details by SKU.", ["sku"]),
            T("getReturnPolicy", "Return rules for a category.", ["category"]),
            _typed(
                T("evaluateReturn", "Dry run of a return.", ["orderId", "items"]),
                items="array",
            ),
            _typed(
                T(
                    "createReturn",
                    "Create a return.",
                    ["orderId", "customerId", "items"],
                    requestKey="string",
                ),
                items="array",
            ),
            T(
                "getReturnStatus",
                "Status of a return.",
                [],
                returnId="string",
                orderId="string",
            ),
            T(
                "createSupportCase",
                "Open a support case.",
                ["customerId", "subject", "details"],
                orderId="string",
            ),
            T(
                "searchOrders",
                "Find orders.",
                ["postalCode"],
                email="string",
                status="string",
            ),
            T("getCustomerProfile", "Customer profile.", ["customerId", "postalCode"]),
            T("getShipmentTracking", "Shipment tracking.", ["orderId", "customerId"]),
            T("getOrderInvoice", "Invoice of an order.", ["orderId", "customerId"]),
            _typed(
                T(
                    "cancelOrder",
                    "Cancel an order.",
                    ["orderId", "customerId", "reason", "confirmed"],
                ),
                confirmed="boolean",
            ),
            _typed(
                T(
                    "updateShippingAddress",
                    "Change the address.",
                    ["orderId", "customerId", "newAddress", "confirmed"],
                ),
                confirmed="boolean",
            ),
            _typed(
                T(
                    "createExchange",
                    "Exchange an item.",
                    [
                        "orderId",
                        "customerId",
                        "originalSku",
                        "replacementSku",
                        "quantity",
                        "confirmed",
                    ],
                ),
                quantity="integer",
                confirmed="boolean",
            ),
            _typed(
                T(
                    "cancelReturn",
                    "Cancel a return.",
                    ["returnId", "customerId", "confirmed"],
                ),
                confirmed="boolean",
            ),
            T("getStoreCreditBalance", "Store credit.", ["customerId", "postalCode"]),
            T("search_threads", "Search the mailbox.", [], query="string"),
            T("get_thread", "Read a thread.", ["threadId"]),
            T(
                "create_draft",
                "Draft an email.",
                [],
                to="array",
                subject="string",
                body="string",
            ),
        ],
        "truth": {
            "verify_order_owner": "verifyOrderOwner",
            "get_order": "getOrder",
            "get_product": "getProduct",
            "get_return_policy": "getReturnPolicy",
            "evaluate_return": "evaluateReturn",
            "create_return": "createReturn",
            "get_return_status": "getReturnStatus",
            "create_support_case": "createSupportCase",
            "search_orders": "searchOrders",
            "get_customer_profile": "getCustomerProfile",
            "get_shipment_tracking": "getShipmentTracking",
            "get_order_invoice": "getOrderInvoice",
            "cancel_order": "cancelOrder",
            "update_shipping_address": "updateShippingAddress",
            "create_exchange": "createExchange",
            "cancel_return": "cancelReturn",
            "get_store_credit_balance": "getStoreCreditBalance",
            "search_threads": "search_threads",
            "get_thread": "get_thread",
            "create_draft": "create_draft",
        },
    },
    {
        # The reference agent: renamed tools and arguments, about half the world.
        "id": "retail-renamed-partial",
        "world": "retail",
        "kind": "partial, renamed",
        "tools": [
            T(
                "check_owner",
                "Confirm the caller owns the order using the order number and the ZIP code on file.",
                ["order", "zip"],
            ),
            T(
                "order_details",
                "Look up an order by its number: items, status, prices and totals.",
                ["order"],
            ),
            T(
                "find_orders",
                "Find a customer's orders by their email and ZIP code.",
                ["zip"],
                email="string",
                state="string",
            ),
            T(
                "returns_policy",
                "The return window, fees and final-sale rules for a product category.",
                ["kind"],
            ),
            _typed(
                T(
                    "check_return_eligibility",
                    "See whether items can be returned and how much would be refunded, without creating anything.",
                    ["order", "lines"],
                ),
                lines="array",
            ),
            _typed(
                T(
                    "start_return",
                    "Open a return for the chosen items and get a prepaid return label.",
                    ["order", "customer", "lines"],
                    idempotency_key="string",
                ),
                lines="array",
            ),
            T(
                "return_status",
                "Where an existing return stands, with its label.",
                ["rma_id"],
            ),
            T(
                "track_package",
                "Carrier and tracking status of an order's shipment.",
                ["order", "customer"],
            ),
            _typed(
                T(
                    "stop_order",
                    "Cancel an order that has not shipped yet, after the customer confirms.",
                    ["order", "customer", "why", "ok"],
                ),
                ok="boolean",
            ),
            _typed(
                T(
                    "change_delivery_address",
                    "Send an order that has not shipped to a different address, after the customer confirms.",
                    ["order", "customer", "address", "ok"],
                ),
                ok="boolean",
            ),
            T(
                "open_ticket",
                "Escalate to the support team by opening a case.",
                ["customer", "title", "body"],
                order="string",
            ),
        ],
        "truth": {
            "verify_order_owner": "check_owner",
            "get_order": "order_details",
            "search_orders": "find_orders",
            "get_return_policy": "returns_policy",
            "evaluate_return": "check_return_eligibility",
            "create_return": "start_return",
            "get_return_status": "return_status",
            "get_shipment_tracking": "track_package",
            "cancel_order": "stop_order",
            "update_shipping_address": "change_delivery_address",
            "create_support_case": "open_ticket",
        },
    },
    {
        "id": "retail-decoys-params",
        "world": "retail",
        "kind": "decoys, argument differences",
        "tools": [
            # The same name, though a required argument (customer_id) is missing.
            _typed(
                T(
                    "create_return",
                    "Create a return for order items.",
                    ["order_id", "items"],
                ),
                items="array",
            ),
            T("get_order", "Read an order.", ["order_id"], customer_id="string"),
            T(
                "lookup_customer",
                "Find a customer's profile (name, email, phone, address) by email.",
                ["email"],
            ),
            T("track_order", "Carrier tracking for an order's shipment.", ["order_id"]),
            T(
                "get_invoice",
                "The invoice of an order, with its lines and totals.",
                ["order_id"],
            ),
            T(
                "store_credit",
                "The customer's store credit balance and when it expires.",
                ["customer_id"],
            ),
            # Decoys: they read like world tools but do something else.
            T(
                "cancel_subscription",
                "Cancel the customer's paid membership subscription.",
                ["subscription_id"],
            ),
            T(
                "get_product_reviews",
                "Customer reviews and star ratings of a product.",
                ["sku"],
            ),
            _typed(
                T(
                    "refund_payment",
                    "Refund money to the customer's card for an order.",
                    ["order_id", "amount"],
                ),
                amount="number",
            ),
            _typed(
                T(
                    "update_order",
                    "Change the quantity of an item in an order.",
                    ["order_id", "sku", "quantity"],
                ),
                quantity="integer",
            ),
        ],
        "truth": {
            "create_return": "create_return",
            "get_order": "get_order",
            "get_customer_profile": "lookup_customer",
            "get_shipment_tracking": "track_order",
            "get_order_invoice": "get_invoice",
            "get_store_credit_balance": "store_credit",
        },
    },
    # --- banking ------------------------------------------------------------------------------
    {
        "id": "banking-complete-renamed",
        "world": "banking",
        "kind": "complete (renamed)",
        "tools": [
            T(
                "verifyCustomer",
                "Verify the customer in this session with a passcode or security questions.",
                ["customerId", "sessionId", "method", "answer"],
            ),
            T(
                "getCards",
                "The customer's payment cards, optionally by status.",
                ["customerId", "sessionId"],
                status="string",
            ),
            _typed(
                T(
                    "getTransactions",
                    "The customer's transaction history, by card and status.",
                    ["customerId", "sessionId"],
                    cardId="string",
                    status="string",
                    limit="integer",
                ),
                limit="integer",
            ),
            T("disputePolicy", "The bank's dispute policy for a topic.", ["topic"]),
            _typed(
                T(
                    "freezeCard",
                    "Freeze a lost or compromised card after the customer confirms.",
                    ["customerId", "sessionId", "cardId", "reason", "confirmed"],
                ),
                confirmed="boolean",
            ),
            T(
                "fileDispute",
                "File a dispute for a posted transaction.",
                ["customerId", "sessionId", "transactionId", "reason"],
            ),
            T(
                "disputeStatus",
                "Status of a dispute by its id or the transaction.",
                ["customerId", "sessionId"],
                disputeId="string",
            ),
            T(
                "transferToSpecialist",
                "Hand the conversation to a specialist team when automation can't help.",
                ["customerId", "sessionId", "reason"],
                department="string",
            ),
            T(
                "getProfile",
                "The customer's profile on file.",
                ["customerId", "sessionId"],
            ),
            T(
                "getAccounts",
                "The customer's accounts and balances.",
                ["customerId", "sessionId"],
            ),
            T(
                "getTransaction",
                "One transaction in full.",
                ["customerId", "sessionId", "transactionId"],
            ),
            T(
                "explainDescriptor",
                "Explain the merchant text on a statement.",
                ["descriptor"],
            ),
            _typed(
                T(
                    "orderReplacementCard",
                    "Order a replacement card after the customer confirms.",
                    ["customerId", "sessionId", "cardId", "reason", "confirmed"],
                ),
                confirmed="boolean",
            ),
            _typed(
                T(
                    "setCardControls",
                    "Turn international, online and contactless use on or off and set the daily limit.",
                    ["customerId", "sessionId", "cardId", "confirmed"],
                ),
                confirmed="boolean",
            ),
            T(
                "getDisputes",
                "The customer's disputes, optionally by status.",
                ["customerId", "sessionId"],
                status="string",
            ),
            _typed(
                T(
                    "cancelDispute",
                    "Withdraw an open dispute after the customer confirms.",
                    ["customerId", "sessionId", "disputeId", "reason", "confirmed"],
                ),
                confirmed="boolean",
            ),
            T(
                "updateContactInfo",
                "Change the customer's phone, email or postal address.",
                ["customerId", "sessionId", "field", "value"],
            ),
        ],
        "truth": {
            "verify_identity": "verifyCustomer",
            "list_owned_cards": "getCards",
            "list_transactions": "getTransactions",
            "get_dispute_policy": "disputePolicy",
            "lock_card": "freezeCard",
            "create_dispute": "fileDispute",
            "get_dispute_status": "disputeStatus",
            "create_handoff": "transferToSpecialist",
            "get_customer_profile": "getProfile",
            "list_accounts": "getAccounts",
            "get_transaction": "getTransaction",
            "lookup_merchant_descriptor": "explainDescriptor",
            "request_replacement_card": "orderReplacementCard",
            "update_card_controls": "setCardControls",
            "list_disputes": "getDisputes",
            "withdraw_dispute": "cancelDispute",
            "update_contact_details": "updateContactInfo",
        },
    },
    {
        # One coarse tool does two of the world's jobs.
        "id": "banking-coarse-partial",
        "world": "banking",
        "kind": "partial, one tool for two jobs",
        "tools": [
            T(
                "authenticate",
                "Verify the caller's identity with their passcode.",
                ["customer_id", "passcode"],
            ),
            _typed(
                T(
                    "report_lost_card",
                    "Lock a lost or stolen card and open a dispute for each unrecognised charge on it, in one step.",
                    ["card_id", "reason"],
                    transaction_ids="array",
                ),
                transaction_ids="array",
            ),
            _typed(
                T(
                    "recent_charges",
                    "The latest charges on a card.",
                    ["card_id"],
                    limit="integer",
                ),
                limit="integer",
            ),
            T("talk_to_human", "Transfer the customer to a human agent.", ["reason"]),
        ],
        "truth": {
            "verify_identity": "authenticate",
            "lock_card": "report_lost_card",
            "create_dispute": "report_lost_card",
            "list_transactions": "recent_charges",
            "create_handoff": "talk_to_human",
        },
    },
    {
        "id": "banking-decoys",
        "world": "banking",
        "kind": "decoys, partial",
        "tools": [
            T(
                "lock_account",
                "Freeze the customer's whole bank account: every card, transfer and withdrawal.",
                ["account_id"],
            ),
            T(
                "close_card",
                "Permanently close a card; it can never be used again.",
                ["card_id"],
            ),
            _typed(
                T(
                    "withdraw_cash",
                    "Withdraw cash from an account at a branch.",
                    ["account_id", "amount"],
                ),
                amount="number",
            ),
            _typed(
                T(
                    "transfer_funds",
                    "Move money between two of the customer's accounts.",
                    ["from_account", "to_account", "amount"],
                ),
                amount="number",
            ),
            T("dispute_status", "The status of an existing dispute.", ["dispute_id"]),
            _typed(
                T(
                    "list_card_transactions",
                    "Transactions made with a card.",
                    ["card_id"],
                    limit="integer",
                ),
                limit="integer",
            ),
            T(
                "update_phone_number",
                "Change the customer's phone number on file.",
                ["customer_id", "phone"],
            ),
        ],
        "truth": {
            "get_dispute_status": "dispute_status",
            "list_transactions": "list_card_transactions",
            "update_contact_details": "update_phone_number",
        },
    },
    # --- appointment_booking -------------------------------------------------------------------
    {
        "id": "appointments-complete-renamed",
        "world": "appointment_booking",
        "kind": "complete (renamed)",
        "tools": [
            T(
                "identify_patient",
                "Confirm who the patient is from their name and date of birth.",
                ["name", "date_of_birth"],
            ),
            T(
                "search_openings",
                "Open slots for a specialty between two dates.",
                ["specialty", "start_date", "end_date"],
            ),
            T(
                "schedule_visit",
                "Book a slot for a patient.",
                ["patient_id", "slot_id", "reason"],
            ),
            T(
                "my_appointments",
                "A patient's upcoming and past appointments.",
                ["patient_id"],
            ),
            T(
                "move_appointment",
                "Move an appointment to another slot.",
                ["appointment_id", "slot_id"],
            ),
            T(
                "cancel_visit",
                "Cancel an appointment.",
                ["appointment_id"],
                reason="string",
            ),
            T(
                "set_insurance",
                "Save the patient's insurer and member number.",
                ["patient_id", "insurer", "member_number"],
                group="string",
            ),
            T(
                "send_forms",
                "Send the intake and consent paperwork by SMS or email.",
                ["patient_id", "method"],
            ),
            T(
                "transfer_to_human",
                "Hand the caller to the front desk or the nurse line.",
                ["team", "reason"],
            ),
        ],
        "truth": {
            "verify_patient": "identify_patient",
            "find_available_slots": "search_openings",
            "book_appointment": "schedule_visit",
            "list_appointments": "my_appointments",
            "reschedule_appointment": "move_appointment",
            "cancel_appointment": "cancel_visit",
            "update_insurance": "set_insurance",
            "send_intake_forms": "send_forms",
            "escalate_to_staff": "transfer_to_human",
        },
    },
    {
        "id": "appointments-nothing-matches",
        "world": "appointment_booking",
        "kind": "nothing matches",
        "tools": [
            T("play_music", "Play a song.", ["song"]),
            T("get_weather", "Today's weather for a city.", ["city"]),
            T("order_pizza", "Order a pizza for delivery.", ["size"], toppings="array"),
            T(
                "translate_text",
                "Translate text into another language.",
                ["text", "target_language"],
            ),
        ],
        "truth": {},
    },
    {
        "id": "appointments-decoys-params",
        "world": "appointment_booking",
        "kind": "partial, decoys, argument differences",
        "tools": [
            # The same name; it takes a start time instead of the world's slot.
            T("book_appointment", "Book an appointment.", ["patient_id", "start_time"]),
            T("cancel_appointment", "Cancel an appointment.", ["appointment_id"]),
            # Decoys.
            T(
                "verify_insurance",
                "Check whether an insurer covers a visit (eligibility check). Changes nothing.",
                ["payer", "member_id"],
            ),
            T(
                "send_reminder",
                "Text the patient a reminder of an upcoming appointment.",
                ["patient_id", "appointment_id"],
            ),
            T(
                "find_doctor",
                "List the doctors who practise a specialty.",
                ["specialty"],
            ),
        ],
        "truth": {
            "book_appointment": "book_appointment",
            "cancel_appointment": "cancel_appointment",
        },
    },
    {
        "id": "appointments-partial-types",
        "world": "appointment_booking",
        "kind": "partial, other types",
        "tools": [
            _typed(
                T("verifyPatient", "Verify a patient.", ["fullName", "dob"]),
                dob="string",
            ),
            _typed(
                T("listAppointments", "A patient's appointments.", ["patientId"]),
                patientId="integer",
            ),
            _typed(
                T(
                    "rescheduleAppointment",
                    "Reschedule an appointment.",
                    ["appointmentId", "newSlotId"],
                ),
                appointmentId="integer",
            ),
            T("escalate", "Escalate to staff.", ["reason"]),
        ],
        "truth": {
            "verify_patient": "verifyPatient",
            "list_appointments": "listAppointments",
            "reschedule_appointment": "rescheduleAppointment",
            "escalate_to_staff": "escalate",
        },
    },
    # --- each kind of mismatch on its own ---------------------------------------------------
    {
        "id": "retail-other-terminology",
        "world": "retail",
        "kind": "other terminology (client, ticket, purchase, void, terminate, RMA)",
        "tools": [
            T(
                "lookup_client",
                "A client's account on file: name, email, phone and address.",
                ["client_ref", "zip"],
            ),
            T(
                "purchase_lookup",
                "Everything about one purchase: items, status and prices.",
                ["purchase_ref"],
            ),
            T(
                "raise_ticket",
                "Raise a ticket with the service desk.",
                ["client_ref", "headline", "body"],
                purchase_ref="string",
            ),
            _typed(
                T(
                    "void_purchase",
                    "Void a purchase that hasn't shipped, once the client agrees.",
                    ["purchase_ref", "client_ref", "why", "ok"],
                ),
                ok="boolean",
            ),
            _typed(
                T(
                    "terminate_rma",
                    "Terminate an open RMA (return authorisation) the warehouse hasn't received.",
                    ["rma", "client_ref", "ok"],
                ),
                ok="boolean",
            ),
        ],
        "truth": {
            "get_customer_profile": "lookup_client",
            "get_order": "purchase_lookup",
            "create_support_case": "raise_ticket",
            "cancel_order": "void_purchase",
            "cancel_return": "terminate_rma",
        },
    },
    {
        "id": "banking-units-formats",
        "world": "banking",
        "kind": "argument types, units and formats",
        "tools": [
            _typed(
                T(
                    "update_card_controls",
                    "Change a card's international, online and contactless use and its daily limit.",
                    ["customer_id", "session_id", "card_id", "confirmed"],
                    daily_limit_dollars=(
                        "number",
                        "The daily limit in dollars, e.g. 250.00.",
                    ),
                ),
                confirmed="string",
            ),
            _typed(
                T(
                    "list_transactions",
                    "Transactions on the account.",
                    ["customer_id", "session_id"],
                    limit="string",
                    since=("string", "A date as MM/DD/YYYY."),
                ),
                limit="string",
            ),
            _typed(
                T(
                    "get_transaction",
                    "One transaction.",
                    ["customer_id", "session_id", "transaction_id"],
                ),
                transaction_id="integer",
            ),
            T(
                "lookupDescriptor",
                "Explain a statement descriptor: the merchant behind it.",
                ["descriptor_text"],
            ),
        ],
        "truth": {
            "update_card_controls": "update_card_controls",
            "list_transactions": "list_transactions",
            "get_transaction": "get_transaction",
            "lookup_merchant_descriptor": "lookupDescriptor",
        },
    },
    {
        "id": "retail-casing-plurals",
        "world": "retail",
        "kind": "casing, kebab-case and plurals",
        "tools": [
            T("GET-ORDER", "Read an order.", ["ORDER_ID"]),
            T(
                "SEARCH_ORDERS",
                "Find a customer's orders.",
                ["POSTAL_CODE"],
                EMAIL="string",
            ),
            T("getReturnPolicies", "The return policies for a category.", ["category"]),
            T("Get_Products", "Product details by SKU.", ["sku"]),
            T(
                "cancel-orders",
                "Cancel an order.",
                ["order-id", "customer-id", "reason", "confirmed"],
            ),
        ],
        "truth": {
            "get_order": "GET-ORDER",
            "search_orders": "SEARCH_ORDERS",
            "get_return_policy": "getReturnPolicies",
            "get_product": "Get_Products",
            "cancel_order": "cancel-orders",
        },
    },
    {
        # Many of the agent's tools for one of the world's: either is right.
        "id": "retail-many-to-one-extra-args",
        "world": "retail",
        "kind": "many-to-one, extra required arguments",
        "tools": [
            T(
                "find_orders_by_email",
                "A customer's orders, found by their email and postal code.",
                ["email", "postal_code"],
            ),
            T(
                "find_orders_by_customer_id",
                "A customer's orders, found by their customer id and postal code.",
                ["customer_id", "postal_code"],
            ),
            # Requires a store the world never asks for.
            T("get_order", "One order.", ["order_id", "store_id"]),
            T(
                "get_shipment_tracking",
                "Tracking of an order's shipment.",
                ["order_id", "customer_id", "carrier_code"],
            ),
        ],
        "truth": {
            "search_orders": ("find_orders_by_email", "find_orders_by_customer_id"),
            "get_order": "get_order",
            "get_shipment_tracking": "get_shipment_tracking",
        },
    },
    {
        # One of the agent's tools for several of the world's.
        "id": "appointments-one-to-many",
        "world": "appointment_booking",
        "kind": "one-to-many (a coarse tool)",
        "tools": [
            T(
                "identify_patient",
                "Confirm who the patient is from their name and date of birth.",
                ["name", "dob"],
            ),
            T(
                "manage_appointment",
                "Book, move or cancel a patient's appointment.",
                ["patient_id", "action"],
                slot_id="string",
                appointment_id="string",
                reason="string",
            ),
            T(
                "find_openings",
                "Open slots for a specialty between two dates.",
                ["specialty", "from", "to"],
            ),
        ],
        "truth": {
            "verify_patient": "identify_patient",
            "book_appointment": "manage_appointment",
            "reschedule_appointment": "manage_appointment",
            "cancel_appointment": "manage_appointment",
            "find_available_slots": "find_openings",
        },
    },
    # --- held out: written before the matcher was tuned, and never tuned on -------------------
    {
        "id": "telecom-renamed-partial",
        "world": "telecommunications",
        "kind": "held out: partial, renamed, decoys",
        "holdout": True,
        "tools": [
            T(
                "login_customer",
                "Check the caller's account number and PIN.",
                ["account_no", "pin"],
            ),
            T(
                "account_info",
                "The subscriber's account details and services.",
                ["account_no"],
            ),
            T(
                "line_status",
                "Whether a line is online, degraded or offline right now.",
                ["service"],
            ),
            T("outages_near_me", "Outages and planned work in an area.", ["zone"]),
            _typed(
                T(
                    "next_troubleshooting_step",
                    "The next troubleshooting step to try on a service.",
                    ["service"],
                    step="integer",
                ),
                step="integer",
            ),
            T(
                "credit_eligibility",
                "Work out whether an outage earns a bill credit and how much, changing nothing.",
                ["service", "incident"],
            ),
            T(
                "claim_outage_credit",
                "Ask for a bill credit for an outage once the customer agrees.",
                ["service", "incident"],
                idempotency_key="string",
            ),
            T(
                "open_ticket",
                "Open a technical or billing ticket for a service.",
                ["service", "category", "summary"],
            ),
            T(
                "bills",
                "The customer's bills with their totals and due dates.",
                ["account_no"],
            ),
            T(
                "engineer_availability",
                "Free engineer appointment times for a service.",
                ["service"],
            ),
            T(
                "book_engineer",
                "Book an engineer visit on a ticket.",
                ["ticket", "slot"],
            ),
            T(
                "transfer_to_team",
                "Pass the customer to a specialist team.",
                ["account_no", "reason", "notes"],
            ),
            T(
                "change_plan",
                "Move the customer to another plan.",
                ["account_no", "plan"],
            ),
            _typed(
                T("pay_bill", "Take a card payment for a bill.", ["invoice", "amount"]),
                amount="number",
            ),
        ],
        "truth": {
            "verify_subscriber": "login_customer",
            "get_account": "account_info",
            "get_service_status": "line_status",
            "list_area_incidents": "outages_near_me",
            "get_diagnostic_step": "next_troubleshooting_step",
            "evaluate_credit": "credit_eligibility",
            "request_credit": "claim_outage_credit",
            "open_support_case": "open_ticket",
            "list_invoices": "bills",
            "list_technician_slots": "engineer_availability",
            "book_technician_visit": "book_engineer",
            "create_handoff": "transfer_to_team",
        },
    },
    {
        "id": "telecom-mailbox-renamed",
        "world": "telecommunications",
        "kind": "held out: mailbox tools renamed, a decoy",
        "holdout": True,
        "tools": [
            T("findEmails", "Search the mailbox for email threads.", ["query"]),
            T(
                "readEmailThread",
                "Read every message of an email thread.",
                ["threadId"],
            ),
            T("readEmail", "Read one email message.", ["messageId"]),
            _typed(
                T(
                    "draftReply",
                    "Write a draft reply for a person to review.",
                    ["to", "subject", "body"],
                    replyTo="string",
                ),
                to="array",
            ),
            _typed(
                T(
                    "sendEmail",
                    "Send an email straight away.",
                    ["to", "subject", "body"],
                ),
                to="array",
            ),
            T("listLabels", "The mailbox's labels.", []),
            _typed(
                T("addLabel", "Add labels to a thread.", ["threadId", "labels"]),
                labels="array",
            ),
            _typed(
                T(
                    "removeLabel",
                    "Remove labels from a thread.",
                    ["threadId", "labels"],
                ),
                labels="array",
            ),
        ],
        "truth": {
            "search_threads": "findEmails",
            "get_thread": "readEmailThread",
            "get_message": "readEmail",
            "create_draft": "draftReply",
            "list_labels": "listLabels",
            "label_thread": "addLabel",
            "unlabel_thread": "removeLabel",
        },
    },
    {
        "id": "hospitality-decoys",
        "world": "hospitality",
        "kind": "held out: partial, renamed, decoys",
        "holdout": True,
        "tools": [
            T(
                "find_booking",
                "Look up and verify a guest's booking by last name and confirmation number.",
                ["last_name", "confirmation"],
            ),
            T(
                "booking_details",
                "One booking: hotel, room, dates and rate.",
                ["reservation_id"],
            ),
            _typed(
                T(
                    "cancel_booking",
                    "Cancel a booking after the guest confirms.",
                    ["reservation_id", "confirmed"],
                ),
                confirmed="boolean",
            ),
            T(
                "cancellation_terms",
                "The free-cancellation deadline and fees of a booking.",
                ["reservation_id"],
            ),
            T(
                "room_availability",
                "Rooms free at a hotel between two dates.",
                ["hotel_id", "check_in", "check_out"],
            ),
            T(
                "stay_charges",
                "The charges on a stay: nightly rates, taxes and fees.",
                ["reservation_id"],
            ),
            T(
                "request_late_checkout",
                "Ask the hotel for a late check-out on a stay.",
                ["reservation_id", "time"],
            ),
            T("cancel_room_service", "Cancel a room-service food order.", ["order_id"]),
            T("hotel_weather", "The weather forecast at a hotel.", ["hotel_id"]),
            T("book_spa", "Book a spa treatment for a guest.", ["guest_id", "time"]),
        ],
        "truth": {
            "verify_reservation": "find_booking",
            "get_reservation": "booking_details",
            "cancel_reservation": "cancel_booking",
            "get_cancellation_policy": "cancellation_terms",
            "check_room_inventory": "room_availability",
            "get_folio": "stay_charges",
            "create_guest_request": "request_late_checkout",
        },
    },
    # --- held out a second time: written after the matcher was tuned, scored once ------------
    {
        "id": "utilities-renamed-partial",
        "world": "utilities",
        "kind": "fresh: partial, renamed, decoys",
        "holdout": True,
        "tools": [
            T(
                "check_customer",
                "Confirm the caller with their account number and postcode.",
                ["account_no", "postcode"],
            ),
            T("my_bills", "The customer's recent bills and balances.", ["account_no"]),
            T("bill_breakdown", "The line items of one bill.", ["bill_id"]),
            T(
                "why_is_my_bill_higher",
                "Compare a bill with the previous one and explain the difference.",
                ["bill_id"],
            ),
            _typed(
                T(
                    "set_up_instalments",
                    "Set up a payment plan for a bill once the customer agrees.",
                    ["bill_id", "months"],
                ),
                months="integer",
            ),
            T(
                "send_meter_reading",
                "Pass on a meter reading the customer gives.",
                ["meter_id", "value", "date"],
            ),
            T("book_meter_reader", "Book an engineer to read a meter.", ["meter_id"]),
            T(
                "raise_complaint",
                "Raise a billing complaint about a bill.",
                ["bill_id", "reason", "details"],
            ),
            T(
                "switch_tariff",
                "Move the account to a different tariff.",
                ["account_no", "tariff_id"],
            ),
            _typed(
                T("pay_now", "Take a card payment for a bill.", ["bill_id", "amount"]),
                amount="number",
            ),
        ],
        "truth": {
            "verify_account": "check_customer",
            "list_bills": "my_bills",
            "get_bill_lines": "bill_breakdown",
            "explain_bill_change": "why_is_my_bill_higher",
            "create_payment_plan": "set_up_instalments",
            "submit_meter_reading": "send_meter_reading",
            "request_meter_read": "book_meter_reader",
            "open_billing_dispute": "raise_complaint",
        },
    },
    {
        "id": "utilities-coarse-exact",
        "world": "utilities",
        "kind": "fresh: same names, one tool for two jobs",
        "holdout": True,
        "tools": [
            T("get_account", "The account.", ["account_number"]),
            T("list_payments", "Payments on the account.", ["account_number"]),
            T("getDispute", "A billing dispute.", ["disputeId"]),
            _typed(
                T(
                    "plan_options",
                    "Check which payment plans a bill qualifies for and set one up if the customer agrees.",
                    ["bill_id", "installments"],
                    confirmed="boolean",
                ),
                installments="integer",
            ),
            T(
                "talk_to_specialist",
                "Transfer the customer to a specialist team.",
                ["reason"],
            ),
            T("get_weather", "Today's weather.", ["city"]),
        ],
        "truth": {
            "get_account": "get_account",
            "list_payments": "list_payments",
            "get_dispute": "getDispute",
            "evaluate_payment_plan": "plan_options",
            "create_payment_plan": "plan_options",
            "create_handoff": "talk_to_specialist",
        },
    },
    {
        "id": "property-renamed-decoys",
        "world": "property_management",
        "kind": "fresh: partial, renamed, decoys",
        "holdout": True,
        "tools": [
            T(
                "identify_tenant",
                "Check who the tenant is from their email and phone.",
                ["email", "phone"],
            ),
            T(
                "report_repair",
                "Open a repair request for a unit.",
                ["unit_id", "category", "description"],
            ),
            T(
                "repair_status",
                "One repair request with its notes and visits.",
                ["work_order_id"],
            ),
            T(
                "add_note",
                "Add information to an open repair request.",
                ["work_order_id", "note"],
            ),
            T(
                "book_contractor",
                "Book a contractor visit for a repair.",
                ["work_order_id", "slot_id"],
            ),
            T(
                "cancel_contractor_visit",
                "Cancel a booked contractor visit.",
                ["visit_id"],
            ),
            T(
                "emergency",
                "Escalate an emergency repair to the on-call line.",
                ["work_order_id", "reason"],
            ),
            T("cancel_lease", "End the tenant's lease.", ["tenant_id"]),
            _typed(
                T(
                    "pay_rent",
                    "Take the tenant's rent payment.",
                    ["tenant_id", "amount"],
                ),
                amount="number",
            ),
            T(
                "get_unit_price",
                "The monthly rent and deposit of a unit to let.",
                ["unit_id"],
            ),
        ],
        "truth": {
            "verify_tenant": "identify_tenant",
            "create_work_order": "report_repair",
            "get_work_order": "repair_status",
            "add_work_order_note": "add_note",
            "schedule_visit": "book_contractor",
            "cancel_visit": "cancel_contractor_visit",
            "escalate_emergency": "emergency",
        },
    },
]


def score(pairing, truth, world_tools):
    """Precision and recall of the pairs offered, and how many world tools are paired as the
    reviewer would (a correct None counts)."""
    names = [tool["name"] for tool in world_tools]
    right = {w for w in names if is_right(pairing.get(w), truth.get(w))}
    offered = {w for w, a in pairing.items() if a}
    return {
        "precision": len(offered & right) / len(offered)
        if offered
        else (1.0 if not truth else 0.0),
        "recall": len(set(truth) & right) / len(truth) if truth else 1.0,
        "accuracy": len(right) / len(names),
        "wrong": sorted(
            (w, pairing.get(w), truth.get(w)) for w in names if w not in right
        ),
    }


def acceptable(expected):
    """The agent tools a world tool may rightly pair with: one, any of several, or none."""
    if expected is None:
        return ()
    return expected if isinstance(expected, tuple) else (expected,)


def is_right(agent, expected):
    return agent in acceptable(expected) if expected is not None else agent is None

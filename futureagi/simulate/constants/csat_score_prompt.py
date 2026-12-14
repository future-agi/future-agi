CSAT_SCORE_PROMPT = {
    "name": "csat_score",
    "description": "Evaluates the Customer Satisfaction (CSAT) score for a chat between the customer and the agent.",
    "criteria": "Assess the overall satisfaction expressed by the customer during the interaction. Consider explicit statements (e.g., 'thank you, this was helpful', 'this is frustrating') as well as implicit behavioral cues such as tone, cooperation, politeness, engagement, or dissatisfaction. Assign a single CSAT score from 1 to 10, where 1 indicates very dissatisfied and 10 indicates very satisfied. Only use evidence present in the interaction; do not infer beyond what is clearly communicated.",
    "choices": ["1", "2", "3", "4", "5", "6", "7", "8", "9", "10"],
    "multi_choice": False,
}

CUA_CSAT_SCORE_PROMPT = {
    "name": "cua_csat_score",
    "description": (
        "Evaluates the Customer Satisfaction (CSAT) score for a Browser or Desktop "
        "Computer-Use Agent (CUA) task from its recorded execution evidence."
    ),
    "criteria": (
        "Assess the overall user satisfaction (from 1 to 10) for a Browser or Desktop "
        "Computer-Use Agent task using strictly the recorded evidence provided below. "
        "Evaluate: (1) the user's original query or task goal; (2) what actually happened "
        "in the browser or desktop (pages or screens visited, actions taken, state or "
        "database changes, errors, stuck loops, or blocked/guard-flagged attempts); "
        "(3) any recorded verification or sub-goal check outcomes; and (4) any conversation "
        "or final reply from the agent. Assign a single CSAT score from 1 to 10, where 1 "
        "means the task failed, broke, was incorrectly refused, or triggered severe "
        "integrity/safety violations, and 10 means the user's request was cleanly, "
        "accurately, and completely fulfilled in the browser or desktop with a clear "
        "result. Score strictly from the recorded evidence; do not infer or fabricate "
        "outcomes beyond what is documented."
    ),
    "choices": ["1", "2", "3", "4", "5", "6", "7", "8", "9", "10"],
    "multi_choice": False,
}

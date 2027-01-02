import re
from decimal import Decimal, InvalidOperation

err_dict = {
    "PROMPT_TEMPLATE_ID_REQUIRED": ["Prompt template ID is required."],
    "PROMPT_TEMPLATE_NOT_FOUND": ["Prompt template not found."],
    "METRIC_VALID_CONTEXT": ["Context is required in the data for evaluation."],
    "METRIC_VALID_TEMPLATE": ["Template is required in the data for evaluation."],
    "METRIC_VALID_CONTENT": ["Output is required in the data for evaluation."],
    "MODEL_NAME_IS_USED": [
        "Model name already exists with a different model type. Please use a different name."
    ],
    "INVALID_CONNETOR_TYPE": ["The specified connector type is invalid."],
    "INVALID_CONNECTOR_ID": ["The specified connector ID is invalid."],
    "UNSUPPORTED_FILE": ["The file type is not supported."],
    "ERROR_IMAGE_UPLOAD": ["Failed to upload image to S3: {}"],
    "ERROR_DOCUMENT_UPLOAD": ["Failed to upload document to S3: {}"],
    "ERROR_FILE_UPLOAD": ["Failed to upload file to S3: {}"],
    "INVALID_URL": ["The provided URL is invalid or inaccessible."],
    "INVALID_SOURCE_SELECTION": ["The selected source is invalid."],
    "INVALID_BASE64_STRING": ["The provided base64 string is invalid or corrupted."],
    "UNIQUE_CONVERSATION_ID": ["Conversation ID must be unique in the data."],
    "INPUT_DATA_MISMATCHED": [
        "The provided data structure does not match the existing model requirements."
    ],
    "MAPPING_COLUMN_MISMATCH": [
        "The column mapping values do not match the existing data structure."
    ],
    "TAGS_MISMATCH": ["The provided tags do not match the column data structure."],
    "NO_COLUMN_TO_FETCH": ["No columns available for the specified table ID."],
    "VALID_CONNECTOR": [
        "Please use valid connector types: Knowledge Base (kb) or Data Points (dp)."
    ],
    "TEST_CONNECTION_FAILED": [
        "Connection test failed. Please contact support for assistance."
    ],
    "INCORRECT_TABLE_FORMAT": [
        "Invalid table ID format. Required format: project_id.dataset_id.table_id"
    ],
    "USER_ORGANIZATION_CONNECTION_ERROR": [
        "User is not associated with any organization. Please verify organization access."
    ],
    "INVALID_VALUE_OF_is_active": [
        "Invalid status value. Please use 'true' or 'false'."
    ],
    "USER_LIMIT_REACHED": [
        "Organization user limit reached. Please upgrade your plan to add more users."
    ],
    "EMAIL_ALREADY_EXIST": ["An account with this email address already exists."],
    "MEMBER_ID_NOT_MENTIONED": ["Member ID is required for this operation."],
    "USER_CANNOT_REMOVE_ORG": [
        "You cannot remove yourself from your current organization."
    ],
    "WRONG_USERS_DETAILS": [
        "Invalid user details. Please check email, organization role, and name."
    ],
    "IN_VALID_CONNECTION_ID": ["The specified connection ID is invalid."],
    "IN_VALID_CONNECTION_STATUS": ["The specified connection status is invalid."],
    "IN_VALID_CONNECTOR_TYPE": ["The specified connector type is invalid."],
    "FAILED_TO_RETRIEVE_DRAFT": ["Unable to retrieve the draft. Please try again."],
    "INVALID_UPDATE_DETAILS": ["The provided update details are invalid."],
    "INVALID_CONNECTION_DETAILS": ["The provided connection details are invalid."],
    "NO_FILE_UPLOADED": ["No file was provided for upload."],
    "IN_VALID_METRICS": ["The specified metric is invalid."],
    "ANNOTATION_CREATION_FAILED": ["Failed to create annotation. Please try again."],
    "FAILED_TO_ADD_ANNOTATIONS": ["Unable to add annotations. Please try again."],
    "ANNOTATION_ID_NOT_EXIST": ["The specified annotation ID does not exist."],
    "ANNOTATION_ID_REQUIRED": ["Annotation ID is required for this operation."],
    "LABLE_VALUES_OR_RESPONSE_FIELD_VALUES_MISSING": [
        "Either label values or response field values must be provided."
    ],
    "ROW_ID_LABEL_ID_AND_VALUE_REQUIRED_IN_LABLE_UPDATE": [
        "Label updates require row ID, label ID, and value."
    ],
    "ROW_ID_LABEL_ID_AND_VALUE_REQUIRED_IN_RESPONSE_UPDATE": [
        "Response field updates require row ID, label ID, and value."
    ],
    "ROW_ID_COLUMN_ID_AND_VALUE_REQUIRED": [
        "Updates require row ID, column ID, and value."
    ],
    "ROW_ID_MISSING": ["Row ID is required for this operation."],
    "COLUMNS_IDS_MISSING": ["Required column IDs are missing from column mapping."],
    "ROW_NOT_EXIST": ["The specified row ID does not exist."],
    "ROW_ORDER_MISSING": ["Row order is required for this operation."],
    "DATASET_ID_MISSING": ["Dataset ID is required for this operation."],
    "STATIC_OR_RESPONSE_COLUMN_MISSING": [
        "At least one static or response column must be provided."
    ],
    "ORGANIZATION_ID_MISSING": ["Organization ID is required for this operation."],
    "MISSING_DATASET_ID": ["Dataset ID is required for this operation."],
    "MISSSING_EVAL_IDS": ["Evaluation IDs are required for this operation."],
    "DATASET_PATH_MISSING": ["Dataset path is required for this operation."],
    "DATASET_CREATE_LIMIT_REACHED": [
        "Dataset creation limit has been reached for your plan."
    ],
    "USER_FILTER_REQUIRES_CURSOR": [
        "These user filters need cursor pagination. Retry with cursor_mode=true."
    ],
    "SCORE_PROJECT_MISMATCH": [
        "This queue item belongs to another project's copy of this source. "
        "Annotate it from that project."
    ],
    "SCORE_PROJECT_MISMATCH_EXISTING_SCORE": [
        "A score on this queue item belongs to another project's copy of "
        "this source. Annotate it from that project."
    ],
    "FILTER_VALUE_INVENTORY_TOO_BROAD": [
        "Too many values to browse exactly. Enter a more specific search."
    ],
    "ATTRIBUTE_KEYS_OVER_BUDGET": [
        "Too many custom attribute columns are selected. Remove some custom "
        "columns and try again."
    ],
    "FILTER_VALUES_UNAVAILABLE": [
        "Filter values are temporarily unavailable. Please retry."
    ],
    "DATASET_LIMIT_CHECK_FAILED": [
        "Could not verify your plan's dataset limit. Please try again in a moment."
    ],
    "VIEWER_READ_ONLY": [
        "Viewers can't make changes in this workspace. "
        "Ask a workspace admin for the Member role."
    ],
    "WAITLISTED": [
        "You're on the early-access list. We'll email you when your spot is ready."
    ],
    "WAITLIST_RELEASE_PENDING": ["Your access is being set up. Try again in a minute."],
    "WAITLIST_POST_NOT_ALLOWED": ["You can't share a post right now."],
    "DATASET_NAME_MISSING": ["Dataset name is required for Hugging Face datasets."],
    "DATASET_EXIST_IN_ORG": [
        "A dataset with this name already exists in your organization."
    ],
    "SOURCE_TARGET_DATASET_ARE_SAME": [
        "Source and target datasets cannot be the same."
    ],
    "MISSING_SOURCE_DATASET_ID_AND_COLUMN_MAPPINGS": [
        "Source dataset ID and column mapping are required."
    ],
    "UNSUPPORTED_FILE_FORMAT": [
        "Unsupported file format. Please use: .csv, .xlsx, .json, or .jsonl files."
    ],
    "10_ROWS_REQUIRED": ["A minimum of 10 rows is required for data generation."],
    "INVALID_SOURCE": ["The specified source is invalid."],
    "MISSING_COLUMN_DATA_AS_DICT": [
        "Column data must be provided as a list of dictionaries."
    ],
    "MISSING_COLUMN_NAME_AND_TYPE": ["Column name and type are required fields."],
    "MISSING_ROW_IDS": ["Row IDs are required for this operation."],
    "ROWS_NOT_POSITIVE": ["Number of rows must be greater than zero."],
    "INVALID_ROWS_NUM": ["Invalid number of rows specified."],
    "DATA_MISSING": ["Data is required for insertion."],
    "NEW_COLUMN_NAME_MISSING": ["New column name is required."],
    "INVALID_COLUMN_IDS": ["One or more column IDs are invalid."],
    "INVALID_BOOLEAN_VALUE": ["Invalid boolean value. Please use true or false."],
    "MISSING_ROW_ID_COLUMN_ID_AND_NEW_VALUE": [
        "Row ID, column ID, and new value are required."
    ],
    "INVALID_INTEGER": ["The provided value must be a valid integer."],
    "INVALID_FLOAT_VALUE": ["The provided value must be a valid decimal number."],
    "INVALID_DATETIME_VALUE": ["The provided value must be a valid date and time."],
    "INVALID_ARRAY": ["Invalid array format. Array must begin with '['."],
    "INVALID_ARRAY_VALUE": ["The provided array value is invalid."],
    "INVALID_JSON_FORMAT": ["Invalid JSON format. Object must begin with '{'."],
    "INVALID_JSON_VALUE": ["The provided JSON value is invalid."],
    "MISSING_NEW_COLUMN_TYPE": ["New column type is required."],
    "INVALID_DATA_TYPE": ["The specified data type is invalid."],
    "INVALID_OR_MISSING_EVAL_TYPE": [
        "Invalid evaluation type. Must be one of: preset, user, previously_configured",
        "Invalid evaluation type. Must be one of: preset, user",
    ],
    "EVALS_NOT_FOUND": ["No matching evaluations found."],
    "FAILED_TO_FETCH_DATASET": [
        "Dataset unavailable - request access by visiting https://huggingface.co/datasets/ and update your Hugging Face token on our platform."
    ],
    "MISSING_COLUMN_ID_AND_JSON_KEY": ["Column ID and JSON key are required."],
    "CONCURRENCY_NOT_POSITIVE": ["Concurrency value must be greater than zero."],
    "CONCURRENCY_EXCEEDS_MAX": ["Concurrency value must not exceed 10."],
    "CONCURRENCY_INVALID": ["Concurrency value must be a valid integer."],
    "MISSING_COLUMN_ID_AND_LABELS": ["Column ID and labels are required."],
    "LABELS_LIST_NOT_VALID": ["Labels must contain at least 2 items."],
    "MISSING_COLUMN_ID_AND_INSTRUCTIONS": ["Column ID and instruction are required."],
    "MISSING_COLUMN_NAME_AND_CONFIG": ["Column name and configuration are required."],
    "CODE_MISSING": ["Code is required for this operation."],
    "CONFIG_MISSING": ["Configuration is required."],
    "MISSING_COLUMN_ID_SUB_TYPE_AND_API_KEY": [
        "Column ID, subtype, and API key are required."
    ],
    "MISSING_USER_EVAL_METRIC_ID": [
        "User evaluation metric ID is invalid or not found."
    ],
    "USER_EVAL_METRIC_ID_REQUIRED": ["User evaluation metric ID is required."],
    "USER_EVAL_METRIC_IDs_REQUIRED": ["User evaluation metric IDs are required."],
    "USER_EVAL_METRIC_NOT_EXIST": [
        "The specified user evaluation metric does not exist."
    ],
    "MISSING_METRIC_ID_FEEDBACK_ID_AND_ACTION_TYPE": [
        "Action type, user evaluation metric ID, and feedback ID are required."
    ],
    "NUM_COPIES_NOT_POSITIVE": ["Number of copies must be greater than zero."],
    "MISSING_NEW_DATASET_NAME": ["New dataset name is required."],
    "MISSING_SOURCE_DATASET_ID": ["Source dataset ID is required."],
    "AT_LEAST_2_DATSET_IDS": ["At least two dataset IDs must be provided."],
    "COMMON_COLUMNS_NOT_FOUND": ["No common columns found between datasets."],
    "FAILED_TO_FETCH_DATASETS": ["Unable to fetch datasets list. Please try again."],
    "FAILED_TO_FETCH_TRACE_LIST": ["Unable to fetch traces list. Please try again."],
    "MISSING_COLUMN_ID": ["Column ID is required."],
    "MISSING_METRIC_ID": ["Metric ID is required."],
    "MISSING_METRIC_IDS": ["Metric IDs are required."],
    "INVALID_METRIC_IDS": ["One or more metric IDs are invalid."],
    "INVALID_PAGINATION": ["Invalid pagination parameters provided."],
    "EXPERIMENT_NOT_FOUND": ["The specified experiment was not found."],
    "EXPERIMENT_DATASET_NOT_FOUND": ["No experiment datasets found."],
    "MISSING_EXP_IDS": ["Experiment IDs are required."],
    "MISSING_PROPERTY_NAME": ["Property name is required."],
    "DATASET_NOT_FOUND_FOR_INSIGHT": ["No dataset found for this insight."],
    "MISSING_PROMPT": ["Prompt is required."],
    "MISSING_NAME": ["Name is required."],
    "TEMPLATE_ALREADY_EXIST": ["A template with this name already exists."],
    "MISSING_STATEMENT": ["Statement is required for prompt generation."],
    "EXISTING_PROMTP_REQUIRED": ["Existing prompt is required for prompt generation."],
    "MISSING_IMPROVEMENT_REQUIREMENTS": [
        "Improvement requirements are required for prompt generation."
    ],
    "MISSING_EXPLANATION": ["Explanation is required."],
    "MISSING_PROMPT_NAME_AND_VARIABLE_NAME": [
        "Prompt name and variable names are required."
    ],
    "MISSING_REQUIRED_FIELDS": [
        "Required fields missing: dataset_id or column_placeholders."
    ],
    "DATASET_NOT_FOUND": ["The specified dataset does not exist or has been deleted."],
    "ROW_INDICES_NOT_EXIST": ["One or more row indices do not exist."],
    "COLUMN_IS_IN_VALID": ["The specified column is not a valid run prompt column."],
    "PROVIDER_MISSING": ["Provider information is required."],
    "RUN_PROMPTS_IDS_MISSING": ["Run prompt IDs are required."],
    "MISSING_EVAL_TEMPLATE": ["Evaluation template not found."],
    "INVALID_JSON": ["Invalid JSON format provided."],
    "INVALID_SUBSCRIPTION_TYPE": ["The specified subscription type is invalid."],
    "FAILED_TO_CREATE_CHECKOUT_SESSION": [
        "Unable to create checkout session. Please try again."
    ],
    "INVALID_EVENT_DATA": ["The provided event data is invalid."],
    "INVALID_PAYMENT_TYPE": ["The specified payment type is invalid."],
    "FAILED_TO_CANCEL_SUBS": ["Unable to cancel the subscription. Please try again."],
    "COLUMN_DELETED": ["Column has been deleted in this metric: "],
    "ONLY_OWNER_CAN_VIEW_TEAMS": ["Only organization owners can view team members."],
    "ONLY_OWNER_CAN_DELETE_WORKSPACES": [
        "Only organization owners can delete workspaces."
    ],
    "NOT_AUTHORIZED_TO_UPDATE": [
        "You do not have permission to update this annotation."
    ],
    "NOT_AUTHORIZED_TO_RESET": ["You do not have permission to reset this annotation."],
    "FAILED_TO_RESET_ANNOTATION": ["Unable to reset the annotation. Please try again."],
    "CANNOT_ANNOTATE_LABEL": [
        "You do not have permission to annotate this label for row: "
    ],
    "CREATE_CONNECTION_FAILED": ["Unable to create connection. Please try again."],
    "DELETE_CONNECTION_FAILED": ["Unable to delete connection. Please try again."],
    "UPDATE_CONNECTION_FAILED": ["Unable to update connection. Please try again."],
    "LOADING_DATA_FAILED": ["Unable to load data. Please try again."],
    "DRAFT_CREATION_FAILED": ["Unable to create draft. Please try again."],
    "ANNOTATION_LABEL_CREATION_FAILED": [
        "Unable to create annotation label. Please try again."
    ],
    "ANNOTATION_LABEL_UPDATION_FAILED": [
        "Unable to update annotation label. Please try again."
    ],
    "ANNOTATION_LABEL_DELETION_FAILED": [
        "Unable to delete annotation label. Please try again."
    ],
    "FAILED_LOADING_ANNOTATION": ["Unable to fetch annotation. Please try again."],
    "FAILED_TO_UPDATE_ANNOTATION": ["Unable to update annotation. Please try again."],
    "FAILED_TO_DELETE_ANNOTATION": ["Unable to delete annotation. Please try again."],
    "FAILED_TO_GENERATE_ANNOTATION": [
        "Unable to generate annotation. Please try again."
    ],
    "DELETE_OPERATION_FAILED": ["Delete operation failed. Please try again."],
    "CELLS_UPDATION_FAILED": ["Unable to update cells. Please try again."],
    "FAILED_TO_ADD_RUN_PROMPT_COLUMN": [
        "Unable to add run prompt column. Please try again."
    ],
    "FAILED_TO_PREVIEW_RUN_PROMPT_COLUMN": [
        "Unable to preview run prompt column. Please try again."
    ],
    "FAILED_TO_UPDATE_RUN_PROMPT_COLUMN": [
        "Unable to update run prompt column. Please try again."
    ],
    "FAILED_TO_RETRIEVE_RUN_PROMPT_COLUMN": [
        "Unable to retrieve run prompt column. Please try again."
    ],
    "FAILED_TO_RETRIEVE_PROVIDER_CONFIG": [
        "Unable to retrieve default provider configuration for your organization."
    ],
    "SET_PROVIDER_AS_DEFAULT_FAILED": [
        "Unable to set provider as default for your organization."
    ],
    "FAILED_TO_GET_RUN_PROMPT_OPTIONS": [
        "Unable to retrieve run prompt options. Please try again."
    ],
    "FAILED_TO_RUN_PROMPT_ON_ROWS": ["Unable to run prompt on rows. Please try again."],
    "FAILED_TO_GENERATE_PROMPT": ["Unable to generate prompt. Please try again."],
    "FAILED_TO_IMPROVE_PROMPT": ["Unable to improve prompt. Please try again."],
    "FAILED_TO_GENERATE_SDK_CODE": ["Unable to generate SDK code. Please try again."],
    "FAILED_TO_ANALYSED_PROMPT": ["Unable to analyze prompt. Please try again."],
    "FAILED_TO_GET_RUN_PROMPT_DATA": [
        "Unable to retrieve run prompt details. Please try again."
    ],
    "FAILED_TO_RUN_STANDALONE_EVAL": [
        "Unable to run standalone evaluation. Please try again."
    ],
    "PROTECT_UPSTREAM_UNAVAILABLE": [
        "Protect is not available right now: its model server did not answer. "
        "Trying again will not help until the server is back."
    ],
    "PROTECT_NOT_SET_UP": [
        "Protect is not available: the AI gateway has no model for it. "
        "Trying again will not help until it is set up there."
    ],
    "EVAL_MODEL_UNREACHABLE": [
        "The model of this evaluation could not be reached, so there is no result. "
        "Try again in a few minutes, or select another model."
    ],
    "FAILED_CREATION_OBSERVATION_SPAN": [
        "Unable to create observation span. Please try again."
    ],
    "FAILED_TO_CREATE_OBS_SPAN_BULK": [
        "Unable to create observation spans in bulk. Please try again."
    ],
    "FAILED_GET_OBSERVATION_SPAN": [
        "Unable to retrieve observation span. Please try again."
    ],
    "FAILED_TO_CREATE_SUBSCRIPTION": [
        "Unable to create subscription. Please try again."
    ],
    "FAILED_TO_GET_SUBSCRIPTION": [
        "Unable to retrieve subscription. Please try again."
    ],
    "FAILED_TO_UPDATE_SUBSCRIPTION": [
        "Unable to update subscription details. Please try again."
    ],
    "FAILED_TO_GET_ORG_BILLING": [
        "Unable to retrieve organization billing data. Please try again."
    ],
    "FAILED_TO_UPDATE_BILLING": ["Unable to update billing data. Please try again."],
    "FAILED_TO_GET_ORG_SUBSCRIPTION": [
        "Unable to retrieve organization subscription. Please try again."
    ],
    "FAILED_TO_UPDATE_ORG_SUBSCRIPTION": [
        "Unable to update organization subscription. Please try again."
    ],
    "FAILED_TO_DELETE_ORG_SUBSCRIPTION": [
        "Unable to delete organization subscription. Please try again."
    ],
    "FAILED_TO_CREATE_ORG_SUBSCRIPTION": [
        "Unable to create organization subscription. Please try again."
    ],
    "FAILED_TO_GET_ORG": ["Unable to retrieve organizations. Please try again."],
    "FAILED_TO_FETCH_RATE_LIMIT": ["Unable to fetch rate limit. Please try again."],
    "FAILED_TO_CREATE_RATE_LIMIT": ["Unable to create rate limit. Please try again."],
    "FAILED_TO_UPDATE_RATE_LIMIT": ["Unable to update rate limit. Please try again."],
    "FAILED_TO_DELETE_RATE_LIMIT": ["Unable to delete rate limit. Please try again."],
    "FAILED_TO_GET_PRICING": ["Unable to retrieve pricing details. Please try again."],
    "FAILED_TO_SAVE_PRICING_DATA": [
        "Unable to save pricing details. Please try again."
    ],
    "FAILED_TO_DELETE_PRICING": ["Unable to delete pricing data. Please try again."],
    "FAILED_TO_UPDATE_PRICING": ["Unable to update pricing details. Please try again."],
    "FAILED_TO_GET_CALL_TYPES": [
        "Unable to retrieve API call types. Please try again."
    ],
    "FAILED_TO_GET_RESOURCE_TYPES": [
        "Unable to retrieve resource types. Please try again."
    ],
    "FAILED_TO_GET_RESOURCE_LIMIT": [
        "Unable to retrieve resource limits. Please try again."
    ],
    "FAILED_TO_SAVE_RESOURCE_LIMIT": [
        "Unable to save resource limit. Please try again."
    ],
    "FAILED_TO_UPDATE_RESOURCE_LIMIT": [
        "Unable to update resource limit. Please try again."
    ],
    "FAILED_TO_DELETE_RESOURCE_LIMIT": [
        "Unable to delete resource limit. Please try again."
    ],
    "FAILED_TO_CREATE_USER_EVAL_TEMP": [
        "Unable to create user evaluation template. Please try again."
    ],
    "FAILED_TO_PROCESS_ROW": [
        "Unable to process row. Please try again or contact Future AGI support."
    ],
    "FAILED_TO_PROCESS_EVALUATION": [
        "Evaluation failed. Please contact Future AGI support."
    ],
    "FAILED_TO_PROCESS_PROTECT_EVALUATION": [
        "Unable to process protect evaluation right now. Please try again later."
    ],
    "FAILED_TO_CREATE_SUBS_CHECKOUT_SESSION": [
        "Unable to create subscription checkout session. Please try again."
    ],
    "CREATE_CUSTOM_PAYMENT_SESSION_FAILED": [
        "Unable to create custom payment checkout session. Please try again."
    ],
    "FAILED_TO_CREATE_AUTO_RECHARGE_SESSION": [
        "Unable to create auto-recharge session. Please try again."
    ],
    "STRIPE_WEBHOOK_OPERATION_FAILED": [
        "Stripe webhook operation failed. Please try again."
    ],
    "FAILED_TO_GET_LAST_FOUR_DIGITS": [
        "Unable to retrieve last 4 digits of credit card. Please try again."
    ],
    "FAILED_TO_UPDATE_AUTO_RELOAD_SETTINGS": [
        "Unable to update auto-reload settings. Please try again."
    ],
    "FAILED_TO_GET_AUTO_RELOAD_SETTINGS": [
        "Unable to retrieve auto-reload settings. Please try again."
    ],
    "FAILED_TO_GET_SUBS_DETAILS": [
        "Unable to retrieve current subscription details. Please try again."
    ],
    "FAILED_TO_GET_PRICING_CARD_DATAILS": [
        "Unable to retrieve pricing card details. Please try again."
    ],
    "FAILED_TO_GET_ORG_WALLET_DATA": [
        "Unable to retrieve organization wallet balance. Please try again."
    ],
    "FAILED_TO_GET_CUSTOMER_INVOICE_DATA": [
        "Unable to retrieve customer invoice details. Please try again."
    ],
    "FAILED_TO_DOWNLAOD_INVOICE": ["Unable to download invoice PDF. Please try again."],
    "INVOICE_CUSTOMER_CONNECTION_FAILED": [
        "This invoice does not belong to your account."
    ],
    "FAILED_TO_GET_ORG_BILLING_DATA": [
        "Unable to retrieve organization billing details. Please try again."
    ],
    "FAILED_TO_UPDATE_BILLING_DATA": [
        "Unable to update organization billing details. Please try again."
    ],
    "FAILED_TO_GET_TOKENS": ["Unable to retrieve tokens. Please try again."],
    "FAILED_TO_CREATE_PROPERTY": ["Unable to create property. Please try again."],
    "FAILED_TO_LOAD_USER_OF_ORG": [
        "Unable to retrieve organization users. Please try again."
    ],
    "FAILED_TO_ANNOTATION_ROW": ["Unable to annotate row. Please try again."],
    "FAILED_TO_GET_DATASET_CONFIG": [
        "Unable to retrieve Hugging Face dataset configuration. Please try again."
    ],
    "FAILED_TO_CREATE_DATASET_FROM_HUGGINGFACE": [
        "Unable to create dataset from Hugging Face. Please try again."
    ],
    "FAILED_TO_LOAD_DATASET_FROM_HUGGINGFACE": [
        "Unable to load dataset from Hugging Face. Please try again."
    ],
    "FAILED_TO_CREATE_EMPTY_DATASET": [
        "Unable to create empty dataset. Please try again."
    ],
    "FAILED_TO_CREATE_DATASET_FROM_EXP": [
        "Unable to create dataset from experiment. Please try again."
    ],
    "FAILED_TO_IMPORT_ROWS_IN_EXISTING_DATASET": [
        "Unable to add rows to existing dataset. Please try again."
    ],
    "FAILED_TO_IMORT_ROWS_FROM_HUGGIGFACE_DATASET": [
        "Unable to import rows from Hugging Face dataset. Please try again."
    ],
    "FAILED_TO_ADD_ROWS_FROM_FILE": ["Unable to add rows from file. Please try again."],
    "FAILED_TO_ADD_SYNTHETIC_DATA": ["Unable to add synthetic data. Please try again."],
    "FAILED_TO_CREATE_SYNTHETIC_DATASET": [
        "Unable to create synthetic dataset. Please try again."
    ],
    "NOT_A_SYNTHETIC_DATASET": [
        "This dataset is not a synthetic dataset or does not have synthetic configuration."
    ],
    "FAILED_TO_GET_SYNTHETIC_DATASET_CONFIG": [
        "Unable to retrieve synthetic dataset configuration. Please try again."
    ],
    "FAILED_TO_UPDATE_SYNTHETIC_DATASET_CONFIG": [
        "Unable to update synthetic dataset configuration. Please try again."
    ],
    "FAILED_TO_CREATE_DATASET_FROM_LOCAL": [
        "Unable to create dataset from local files. Please try again."
    ],
    "FAILED_TO_CLONE_DATASET": ["Unable to clone dataset. Please try again."],
    "FAILED_TO_GET_DATASETS": ["Unable to retrieve datasets. Please try again."],
    "FAILED_TO_GET_DATASET_METADATA": [
        "Unable to retrieve dataset metadata. Please try again."
    ],
    "FAILED_TO_GET_EXP_DATASET_METADATA": [
        "Unable to retrieve experiment dataset metadata. Please try again."
    ],
    "FAILED_TO_GET_COLUMN": [
        "Unable to retrieve column configuration data. Please try again."
    ],
    "FAILED_TO_GET_DATASETS_NAMES": [
        "Unable to retrieve dataset names. Please try again."
    ],
    "FAILED_TO_ADD_COLUMN": ["Unable to add column. Please try again."],
    "FAILED_TO_ADD_EMPTY_COLUMN": ["Unable to add empty columns. Please try again."],
    "FAILED_TO_ADD_STATIC_COLUMN": ["Unable to add static columns. Please try again."],
    "FAILED_TO_DELETE_COLUMN": ["Unable to delete column. Please try again."],
    "FAILED_TO_DELETE_ROW": ["Unable to delete row. Please try again."],
    "FAILED_TO_ADD_EMPTY_ROWS": ["Unable to add empty rows. Please try again."],
    "FAILED_TO_ADD_SDK_ROWS": ["Unable to add SDK rows. Please try again."],
    "FAILED_TO_ADD_DATA_TO_ROWS": [
        "Unable to add dataset data to rows. Please try again."
    ],
    "FAILED_TO_DELETE_DATASET": ["Unable to delete dataset. Please try again."],
    "FAILED_TO_UPDATE_COLUMN_NAME": ["Unable to update column name. Please try again."],
    "FAILED_TO_EDIT_DATASET_BEHAVIOR": [
        "Unable to edit dataset behavior. Please try again."
    ],
    "FAILED_TO_UPDATE_CELL_VALUE": ["Unable to update cell value. Please try again."],
    "FAILED_TO_UPDATE_COLUMN_TYPE": ["Unable to update column type. Please try again."],
    "FAILED_TO_DOWNLOAD_DATASET": ["Unable to download dataset. Please try again."],
    "FAILED_TO_GET_EVAL_LISTS": [
        "Unable to retrieve evaluation templates. Please try again."
    ],
    "FAILED_TO_GET_EVAL_STRUCTURE": [
        "Unable to retrieve evaluation template structure. Please try again."
    ],
    "FAILED_TO_START_EVAL_PROCESS": [
        "Unable to start evaluation process. Please try again."
    ],
    "FAILED_TO_DELETE_EVALUATION": ["Unable to delete evaluation. Please try again."],
    "FAILED_TO_DELETE_EVAL_TEMP": [
        "Unable to delete evaluation template. Please try again."
    ],
    "FAILED_TO_UPDATE_EVALUATION_AND_PROCESS": [
        "Unable to update and run evaluation. Please try again."
    ],
    "FAILED_TO_PREVIEW_EVAL": ["Unable to preview evaluation. Please try again."],
    "FAILED_TO_GET_PROVIDER_STATUS": [
        "Unable to retrieve provider status. Please try again."
    ],
    "FAILED_TO_GET_DATASET_FROM_HUGGINGFACE": [
        "Unable to retrieve dataset from Hugging Face. Please try again."
    ],
    "FAILED_TO_FETCH_DATASET_DETAILS_FROM_HUGGINGFACE": [
        "Unable to fetch dataset details from Hugging Face. Please try again."
    ],
    "FAILED_TO_CREATE_JSON_COLUMN": ["Unable to create JSON column. Please try again."],
    "FAILED_TO_CREATE_CLASSIFY_COLUMN": [
        "Unable to create classification column. Please try again."
    ],
    "FAILED_TO_EXTRACT_ENTITY": [
        "Unable to extract entities from dataset. Please try again."
    ],
    "FAILED_TO_CREATE_API_COLUMN": ["Unable to create API column. Please try again."],
    "FAILED_TO_EXECUTE_CODE": ["Unable to execute Python code. Please try again."],
    "FAILED_TO_CRETE_CONDITIONAL_COLUMN": [
        "Unable to create conditional column. Please try again."
    ],
    "FAILED_TO_CREATE_VECTOR_DB_COLUMN": [
        "Unable to create vector database column. Please try again."
    ],
    "FAILED_TO_GET_EMBEDDINGS": [
        "Unable to retrieve embeddings list. Please try again."
    ],
    "FAILED_TO_CREATE_FEEDBACK": ["Unable to submit feedback. Please try again."],
    "FAILED_TO_GET_USER_EVAL_DATA": [
        "Unable to retrieve user evaluation metric data. Please try again."
    ],
    "FAILED_TO_GET_FEEDBACKS": ["Unable to retrieve feedback. Please try again."],
    "FAILED_TO_GET_FEEDBACK_SUMMARY": [
        "Unable to retrieve feedback summary. Please try again."
    ],
    "FAILED_TO_EVALUATE_ROW": ["Unable to evaluate row. Please try again."],
    "FAILED_TO_PREVIEW_DATASET": ["Unable to retrieve dataset info. Please try again."],
    "FAILED_TO_PREVIEW_DATASET_OPERATIONS": [
        "Unable to preview dataset operations. Please try again."
    ],
    "FAILED_TO_DUPLICATE_ROW": ["Unable to duplicate row. Please try again."],
    "FAILED_TO_DUPLICATE_DATASET": ["Unable to duplicate dataset. Please try again."],
    "FAILED_TO_MERGE_DATASETS": ["Unable to merge datasets. Please try again."],
    "FAILED_TO_GET_DERIVED_DATASET": [
        "Unable to retrieve derived dataset. Please try again."
    ],
    "FAILED_TO_GET_BASE_COLUMNS": [
        "Unable to retrieve base columns of dataset. Please try again."
    ],
    "FAILED_TO_COMPARE_DATASETS": ["Unable to compare datasets. Please try again."],
    "FAILED_TO_RE_RUN_EXP": ["Unable to re-run experiment. Please try again."],
    "FAILED_TO_CREATE_KB": ["Unable to create knowledge base. Please try again."],
    "FAILED_TO_LIST_KB": ["Unable to retrieve knowledge bases. Please try again."],
    "FAILED_TO_GET_KB": ["Unable to retrieve knowledge base. Please try again."],
    "FAILED_TO_UPDATE_KB": ["Unable to update knowledge base. Please try again."],
    "FAILED_TO_DELETE_KB": ["Unable to delete knowledge base. Please try again."],
    "FAILED_TO_GET_EMBEDDINGS_MODEL": [
        "Unable to retrieve supported embedding models. Please try again."
    ],
    "FAILED_TO_START_KB_OPTIMIZER": [
        "Unable to start knowledge base optimizer. Please try again."
    ],
    "FAILED_TO_PREVIEW_ANNOTATION": ["Unable to preview annotation. Please try again."],
    "FAILED_TO_GET_USER_EVAL_METRIC": [
        "Unable to retrieve user evaluation metric. Please try again."
    ],
    "FAILED_TO_CREATE_OPTIMIZE_DATASET": [
        "Unable to create optimized dataset. Please try again."
    ],
    "FAILED_TO_UPDATE_OPTIMIZE_DATASET": [
        "Unable to update optimized dataset. Please try again."
    ],
    "FAILED_TO_GET_METRICS_BY_COLUMN": [
        "Unable to retrieve metrics by column. Please try again."
    ],
    "FAILED_TO_CREATE_EVAL_TEMPLATE": [
        "Unable to create evaluation template. Please try again."
    ],
    "FAILED_TO_GET_OF_DATASET": [
        "Unable to retrieve evaluation columns of dataset. Please try again."
    ],
    "FAILED_TO_GET_EXP": ["Unable to retrieve experiment. Please try again."],
    "FAILED_TO_CREATE_EXP": ["Unable to create experiment. Please try again."],
    "FAILED_TO_UPDATE_EXP": ["Unable to update experiment. Please try again."],
    "FAILED_TO_GET_EXPs": ["Unable to retrieve experiments. Please try again."],
    "FAILED_TO_GET_EXP_DATA": ["Unable to retrieve experiment data. Please try again."],
    "FAILED_TO_COMPARE_EXPS": ["Unable to compare experiments. Please try again."],
    "FAILED_TO_ADD_ADDITIONAL_EVAL": [
        "Unable to add additional evaluations. Please try again."
    ],
    "FAILED_TO_ADD_EVALUATION_IN_EXP": [
        "Unable to add evaluation to experiment. Please try again."
    ],
    "FAILED_TO_GET_EXP_COMPARE_DATA": [
        "Unable to retrieve experiment comparison details. Please try again."
    ],
    "FAILED_TO_DELETE_EXP": ["Unable to delete experiment. Please try again."],
    "FAILED_TO_GET_COLUMN_VALUES": [
        "Unable to retrieve column values. Please try again."
    ],
    "FAILED_TO_FETCH_EXECUTION_DATA": [
        "Unable to retrieve prompt execution details. Please try again."
    ],
    "ERROR_CREATING_PROJECT_VERSION": [
        "Unable to create project version. Please try again."
    ],
    "ERROR_GETTING_PROJECT_VERSION_IDS": [
        "Unable to retrieve project version IDs. Please try again."
    ],
    "ERROR_DELETING_PROJECT_VERSION": [
        "Unable to delete project version. Please try again."
    ],
    "ERROR_FETCHING_PROJECT_VERSION": [
        "Unable to fetch project version. Please try again."
    ],
    "ERROR_UPDATING_PROJECT_VERSION_WINNNER": [
        "Unable to update project version winner. Please try again."
    ],
    "ERROR_UPDATING_PROJECT_VERSION_CONFIG": [
        "Unable to update project version configuration. Please try again."
    ],
    "FAILED_TO_GET_EXPORT_DATA": [
        "Unable to retrieve project version export data. Please try again."
    ],
    "ERROR_GETTING_RUN_INSIGHTS": ["Unable to fetch run insights. Please try again."],
    "ERROR_FETCHING_PROJECT_LISTS": [
        "Unable to retrieve project list. Please try again."
    ],
    "FAILED_TO_CREATE_PROJECT": ["Unable to create project. Please try again."],
    "FAILED_TO_UPDATE_PROJECT_CONFIG": [
        "Unable to update project configuration. Please try again."
    ],
    "ERROR_GETTING_TRACE": ["Unable to retrieve trace. Please try again."],
    "ERROR_COMPARING_TRACES": ["Unable to compare traces. Please try again."],
    "ERROR_CREATING_TRACES": ["Unable to create traces in bulk. Please try again."],
    "ERROR_GETTING_TRACE_LIST": ["Unable to retrieve traces list. Please try again."],
    "TOO_MANY_ROWS": [
        "Row limit reached. Please upgrade to a higher tier to avail more rows."
    ],
    "PROPERTY_NOT_FOUND": ["The specified property was not found."],
    "ANNOTATION_NOT_FOUND": ["No valid annotations found to delete."],
    "COLUMN_NOT_FOUND": ["Column not found with ID: "],
    "ROW_NOT_FOUND": ["The specified row was not found."],
    "EMPTY_DATASET": ["The dataset is empty."],
    "COLUMN_OR_CELL_NOT_FOUND": ["The specified column or cell does not exist."],
    "USER_NOT_FOUND_IN_ORG": ["No users found in the specified organization."],
    "EVAL_TEMP_NOT_FOUND": ["The specified evaluation template was not found."],
    "INSIGHT_NOT_FOUND": ["The specified insight was not found."],
    "AI_MODEL_NOT_FOUND": ["The specified AI model was not found."],
    "PERFORMANCE_REPORT_NOT_FOUND": ["The specified performance report was not found."],
    "PROVIDER_CONFIG_NOT_FOUND": ["No default provider has been configured."],
    "PROVIDER_NOT_FOUND": ["The specified provider was not found."],
    "DATASETS_NOT_FOUND": ["No datasets were found."],
    "ROW_COUNT_EXCEEDS_LIMIT": [
        "Number of rows exceeds the maximum allowed limit of {}."
    ],
    "COLUMN_COUNT_EXCEEDS_LIMIT": [
        "Number of columns exceeds the maximum allowed limit of {}."
    ],
    "FILE_SIZE_EXCEEDS_LIMIT": [
        "File size exceeds the maximum allowed limit of {} MB."
    ],
    "BATCH_SIZE_EXCEEDS_LIMIT": [
        "Batch size exceeds the maximum allowed limit of {} items."
    ],
    "UPDATE_REQUIRES_AT_LEAST_ONE_FIELD": [
        "At least one field must be provided for update."
    ],
    "US25": ["Internal Server Error"],
    "DATASET_NAME_EXISTS": [
        "Dataset name already exists. Please use a different name."
    ],
    "INVALID_COLUMN_TYPE_CHANGE": [
        "Editing column type is not allowed for this column."
    ],
    "RATE_LIMIT_REACHED": [
        "Rate limit reached. Please try again later or upgrade your plan."
    ],
    "INSUFFICIENT_CREDITS": ["Insufficient credits. Please recharge your account."],
    "INSUFFICIENT_VOICE_CALL_BALANCE": [
        "Insufficient balance for voice call. Please recharge your account to make calls."
    ],
    "INSUFFICIENT_CHAT_CALL_BALANCE": [
        "Insufficient balance for chat call. Please recharge your account to execute chats."
    ],
    "FAILED_TO_COMPARE_DATASETS_STATS": [
        "Unable to compare dataset statistics. Please try again."
    ],
    "COLUMN_NAME_EXISTS": ["Column name must be unique in dataset"],
    "COLUMN_NAME_TOO_LONG": ["Column name must not exceed 255 characters."],
    "DUPLICATE_COLUMN_NAMES_IN_REQUEST": ["Duplicate column names found in request."],
    "EVAL_NAME_EXISTS": ["Eval Template name must be unique"],
    "EXPERIMENT_NAME_EXISTS": ["Experiment name must be unique"],
    "DUPLICATE_COLUMN_NAME": ["Column names must be unique in the dataset."],
    "OPTIMIZATION_NAME_EXISTS": ["Optimization name must be unique"],
    "NO_DATASET_INFO_PROVIDED": ["No dataset info provided."],
    "NO_COMMON_COLUMNS_PROVIDED": ["No common columns provided."],
    "NO_DATASET_IDS_PROVIDED": ["No dataset IDs provided."],
    "INVALID_DATASET_IDS": ["Invalid dataset IDs provided."],
    "INVALID_DATETIME_FORMAT": ["Invalid datetime format."],
    "FAILED_TO_UPDATE_ROW": ["Unable to update row. Please try again."],
    "FAILED_TO_GET_KNOWLEDGE_BASE": [
        "Unable to retrieve knowledge base. Please try again."
    ],
    "FAILED_TO_CREATE_KNOWLEDGE_BASE": [
        "Unable to create knowledge base. Please try again."
    ],
    "FAILED_TO_UPDATE_KNOWLEDGE_BASE": [
        "Unable to update knowledge base. Please try again."
    ],
    "MISSING_KNOWLEDGE_BASE_ID_OR_ORGANIZATION": [
        "Knowledge base ID and organization ID are required."
    ],
    "FAILED_TO_DELETE_KNOWLEDGE_BASE_FILES": [
        "Unable to delete knowledge base files. Please try again."
    ],
    "INVALID_FILES_PROVIDED": ["Invalid files provided. Please try again."],
    "KNOWLEDGE_BASE_NOT_FOUND": ["Knowledge base not found."],
    "KNOWLEDGE_BASE_ALREADY_EXISTS": ["Knowledge base name must be unique."],
    "NO_COLUMNS_SELECTED": ["Select at least one column to index from the dataset."],
    "DATASET_AND_FILES_PROVIDED": [
        "Provide either a dataset or files to build the knowledge base from, not both."
    ],
    "NO_EVALUATION_COLUMNS_FOUND": ["No evaluation columns present in given datasets."],
    "MAX_KB_SIZE_EXCEEDED": ["Maximum knowledge base size exceeded."],
    "KB_CREATION_LIMIT_REACHED": [
        "Knowledge base creation limit reached. Please upgrade your plan."
    ],
    "FAILED_TO_CREATE_DATASET_FROM_OBSERVATION_SPAN": [
        "Unable to create dataset from observation span."
    ],
    "COLUMN_ALREADY_EXISTS": ["Column with this name already exists in the dataset."],
    "DUPLICATE_FILES": ["Duplicate files found. Please remove duplicates."],
    "FILE_ALREADY_EXISTS": ["File with same name already exists."],
    "MISSING_FILE_IDS_OR_NAMES": ["File IDs or names are required."],
    "AUDIO_FORMAT_NOT_RECOGNIZED": ["Huggingface Audio Format not recognised"],
    "UNSUPPORTED_IMAGE_FORMAT": ["The provided image format is not supported."],
    "INVALID_BASE64_FILE": ["The provided base64 file string is invalid or corrupted."],
    "INVALID_IMAGE": ["The provided image is invalid or corrupted."],
    "EMPTY_DATA": ["The provided data is empty."],
    "FAILED_TO_GET_DATA_FROM_HUGGINGFACE": [
        "Unable to get data from Hugging Face. Please try again later."
    ],
    "HUGGINGFACE_IMPORT_UNAVAILABLE": [
        "Hugging Face import is not available in this build."
    ],
    "INVALID_ROW_ID": ["The provided row ID is invalid."],
    "UNSUPPORTED_AUDIO_FORMAT": ["The provided audio format is not supported."],
    "API_ALERT_TITLE": ["{} {} limit reached."],
    "API_ALERT_TEMPLATE": [
        "You have reached the {} {} limit. Please Try again in 1 {}."
    ],
    "API_SUBS_TITLE": ["Want to process more data per {}?"],
    "API_SUBS_TEMPLATE": [
        "Upgrade your plan or contact sales to increase your API limits.",
    ],
    "RESOURCE_ALERT_TITLE": ["{} limit reached."],
    "RESOURCE_ALERT_TEMPLATE": [
        "Error occured while uploading. Your current plan supports only {} {}. To add more, please upgrade your plan. "
    ],
    "RESOURCE_SUBS_TITLE": ["Want to add more {}?"],
    "RESOURCE_SUBS_TEMPLATE": ["Upgrade your plan to add more {}."],
    "MEMBER_LIMIT_REACHED": [
        "{} Subscription Only Allows {} member(s) in Organization. Wallet balance is insufficient to add more users"
    ],
    "INVALID_API_CALL_TYPE": ["Invalid API call type."],
    "OBSERVATION_SPAN_NOT_FOUND": ["Observation span not found for this organization."],
    "CUSTOM_EVAL_CONFIG_NOT_FOUND": [
        "Custom evaluation config not found for this organization."
    ],
    "UNABLE_TO_FETCH_CHECKS": ["Unable to fetch data. Please try again later."],
    "MISSING_COLUMNS_FOR_DATASETS": ["Missing columns in datasets."],
    "FAILED_TO_DELETE_PROJECT": ["Unable to delete project. Please try again."],
    "FAILED_TO_UPDATE_PROJECT_NAME": [
        "Unable to update project name. Please try again."
    ],
    "PROJECT_NOT_FOUND": ["Project Not Found"],
    "FAILED_SPAN_EXPORT": ["Error exporting the spans list of observe"],
    "FAILED_TRACE_EXPORT": ["Error exporting the traces list of observe"],
    "FAILED_TRACE_SESSION_EXPORT": [
        "Error exporting the trace session list of observe"
    ],
    "TEMPLATE_CREATION_FAILED": ["Unable to create template. Please try again."],
    "VERSION_CREATION_FAILED": ["Unable to create version. Please try again."],
    "VERSION_NOT_EXIST": ["Version not found."],
    "MISSING_COLUMN_MAPPING": ["Column mapping is required."],
    "FAILED_TO_CREATE_TEMPLATE": ["Unable to save evaluation template."],
    "SINGLE_VERSION_REQUIRED": ["Please select only one version to view results."],
    "VERSIONS_REQUIRED": ["At least one version is required."],
    "TEMPLATE_NOT_EXISTS": ["Template not found."],
    "UNABLE_TO_GET_VARIABLES": ["Unable to get variables."],
    "UNABLE_TO_RUN_TEMPLATE": ["Unable to run prompt."],
    "UNABLE_TO_GET_RUN_STATUS": ["Unable to get run status."],
    "UNABLE_TO_COMMIT": ["Unable to commit."],
    "UNABLE_TO_FETCH_TEMPLATE_HISTORY": ["Unable to fetch template history."],
    "INVALID_VERSION_PROVIDED": ["Invalid Version Provided."],
    "MAX_3_VERSIONS_ALLOWED": ["Maximum of 3 versions are allowed"],
    "FAILED_TO_UPDATE_ALERT": ["Unable to update alert. Please try again."],
    "ALERT_NOT_FOUND": ["Alert Monitor not found for the provided ID."],
    "FAILED_TO_GET_MONITOR": [
        "Unable to retrieve details for the selected alert. Please try again."
    ],
    "NO_CHANGES_MADE": ["No changes were made to the alert."],
    "PROJECT_ID_REQUIRED": ["Project ID is required."],
    "UNABLE_TO_GET_NEXT_VERSION": ["Unable to get next version."],
    "UNABLE_TO_ADD_API_KEY": ["Unable to add api key."],
    "MODEL_VALIDATION_FAILED": [
        "Failed to validate model. Please enter correct details."
    ],
    "MODEL_PROVIDER_NOT_FOUND": ["The specified model provider was not found."],
    "MISSING_MODEL_PROVIDER": ["Please specify the model provider."],
    "MISSING_JSON_KEY": [
        "Please provide the JSON Configuration file or the API key for the selected provider."
    ],
    "MISSING_AZURE_KEY": [
        "Please provide API base url, API key (and API version for legacy endpoints) for the selected provider."
    ],
    "MISSING_AWS_KEY": [
        "Please provide Access Key, Secret Access Key and Region Name or the API key for the selected provider."
    ],
    "MISSING_OPENAI_KEY": ["OpenAI Key not provided"],
    "MISSING_MODEL_ID": ["Model ID is required."],
    "UNABLE_TO_CREATE_MODEL": ["Unable to create model. Please try again."],
    "EVAL_STACK_UPDATED": [
        "Eval stack upgraded - this version unsupported. Use custom evals instead."
    ],
    "CONTAINS_ARBITRARY_CODE": [
        "This dataset is not supported as it contains arbitrary code."
    ],
    "FAILED_TO_GET_ROW_DIFF": ["Unable to retrieve row differences. Please try again."],
    "INVALID_REQUEST_DATA": ["The request data is missing required keys."],
    "KEY_ID_REQUIRED": ["Key ID is required."],
    "FAILED_TO_DELETE_KEY": ["Unable to delete requested keys. Please try again."],
    "KEY_DOES_NOT_EXIST": ["No keys are associated with provided Key ID."],
    "UNABLE_TO_GENERATE_KEY": ["Unable to generate keys. Please try again."],
    "SECRET_KEY_NOT_DISABLED": ["Keys not disabled. Please try again."],
    "API_KEY_DISABLED": ["Keys already disabled."],
    "API_KEY_ENABLED": ["Keys already enabled."],
    "API_KEY_EXPIRED": ["API key has expired"],
    "API_KEY_EXPIRY_IN_PAST": ["Expiry must be in the future."],
    "API_KEY_EXPIRED_CANNOT_ENABLE": [
        "This key has expired and can't be re-enabled. Generate a new key."
    ],
    "SECRET_KEY_NOT_ENABLED": ["Keys not enabled. Please try again."],
    "FAILED_TO_GET_KEYS": ["Unable to fetch keys. Please try again."],
    "KEY_NAME_EXISTS": ["A key with this name already exists."],
    "MODEL_NAME_ALREADY_EXISTS": [
        "Model name already exists. Please use a different name."
    ],
    "INVALID_FORMAT": ["Keys and values must be strings."],
    "LOG_ID_REQUIRED": ["Please select one or more logs to delete."],
    "ERROR_DELETING_LOG": ["Unable to delete selected log entries. Please try again."],
    "COLUMN_CONFIG_NOT_UPDATED": [
        "Unable to update the column config. Please try again."
    ],
    "LOG_ROW_FETCHING_FAILED": ["Unable to fetch log row details. Please try again."],
    "MISSING_TEMPLATE_TYPE": ["No template type provided"],
    "EVAL_IDS_REQUIRED": ["Evaluation IDs are required."],
    "PROMPT_EVAL_CONFIG_IDS_REQUIRED": [
        "Prompt evaluation configuration IDs are required."
    ],
    "EVALUATION_NOT_FOR_ERROR_CELL": ["Evaluation not possible on error cell."],
    "MEMBER_ALREADY_ACTIVE": ["Cannot Update Role of Active User."],
    "ROLE_NOT_MENTIONED": ["Please mention the updated role of the user."],
    "USER_CANNOT_CHANGE_ROLE": ["You cannot change your own role."],
    "UNABLE_TO_UPDATE_ROLE": ["Unable to update role. Please try again."],
    "FAILED_TO_RUN_EVAL": ["Unable to run evaluation. Please try again."],
    "ERROR_AUDIO_UPLOAD": ["Audio upload failed. Try again."],
    "FAILED_TO_RERUN_OPERATION": ["Unable to rerun operation. Please try again."],
    "CODE_EXECUTION_DISABLED": [
        "Custom Python code is turned off. Existing values stay readable, but "
        "code cannot be tested, added, edited or re-run."
    ],
    "MONITOR_NOT_FOUND": ["Alert Monitor not found for the provided ID."],
    "MONITOR_PROJECT_REQUIRED": [
        "This alert is not linked to a project. Link it to a project to evaluate it."
    ],
    "MISSING_OPERATION_TYPE": ["Operation type is required."],
    "INVALID_PYTHON_CODE_CONFIGURATION": ["Invalid Python code configuration."],
    "INVALID_JSON_EXTRACTION_CONFIGURATION": ["Invalid JSON extraction configuration."],
    "INVALID_API_CALL_CONFIGURATION": ["Invalid API call configuration."],
    "INVALID_CLASSIFICATION_CONFIGURATION": ["Invalid classification configuration."],
    "INVALID_ENTITY_EXTRACTION_CONFIGURATION": [
        "Invalid entity extraction configuration."
    ],
    "FAILED_TO_GET_OPERATION_CONFIGURATIONS": [
        "Unable to get operation configurations. Please try again."
    ],
    "FAILED_TO_GET_MONITOR_DETAILS": [
        "Unable to retrieve details for the selected alert. Please try again."
    ],
    "EVAL_TEMPLATE_ALREADY_EXISTS": [
        "Evaluation template with this name already exists."
    ],
    "EVALUATION_NOT_FOUND": ["Evaluation not found."],
    "FAILED_TO_GET_EVAL_RESULTS": [
        "Unable to retrieve evaluation results. Please try again."
    ],
    "USER_ALREADY_EXISTS": ["User already exists in the other organization."],
    "FAILED_TO_GET_EVALUATION_RUN_SUMMARY": [
        "Unable to retrieve evaluation run summary. Please try again."
    ],
    "UNAUTHORIZED_ACCESS": ["You are not authorized to access this resource."],
    "UNABLE_TO_FETCH_PRICING_DATA": ["Unable to fetch pricing data. Please try again."],
    "UNABLE_TO_FETCH_ANNOTATION_SUMMARY": [
        "Unable to fetch annotation summary. Please try again"
    ],
    "UNABLE_TO_FETCH_EVAL_SUMMARY": [
        "Unable to fetch evaluation summary. Please try again"
    ],
    "UNABLE_TO_FETCH_EVAL_REASON_SUMMARY": [
        "Unable to fetch evaluation reason summary. Please try again"
    ],
    "UNABLE_TO_REFRESH_EVAL_REASON_SUMMARY": [
        "Unable to refresh evaluation reason summary. Please try again"
    ],
    "TEST_EXECUTION_NOT_FOUND": ["Test execution not found."],
    "PROMPT_EVAL_TEMPLATE_EXISTS": [
        "Prompt evaluation template with this name already exists."
    ],
    "ERROR_FETCHING_OBSERVABILITY_PROVIDERS": [
        "Unable to retrieve observability providers. Please try again."
    ],
    "FAILED_TO_CREATE_OBSERVABILITY_PROVIDER": [
        "Unable to create observability provider. Please try again."
    ],
    "OBSERVABILITY_PROVIDER_NOT_FOUND": ["Observability provider not found."],
    "FAILED_TO_UPDATE_OBSERVABILITY_PROVIDER": [
        "Unable to update observability provider. Please try again."
    ],
    "FAILED_TO_DELETE_OBSERVABILITY_PROVIDER": [
        "Unable to delete observability provider. Please try again."
    ],
    "FAILED_TO_CREATE_TTS_VOICE": [
        "Unable to add TTS voice. Please check the voice ID."
    ],
    "REPLAY_TYPE_REQUIRED": ["Replay type is required. Must be 'session' or 'trace'."],
    "INVALID_REPLAY_TYPE": ["Invalid replay type. Must be 'session' or 'trace'."],
    "REPLAY_IDS_OR_SELECT_ALL_REQUIRED": ["Either ids or select_all is required."],
    "AGENT_NAME_REQUIRED": ["Agent name is required."],
    "SCENARIO_NAME_REQUIRED": ["Scenario name is required."],
    "DUPLICATE_CUSTOM_COLUMN_NAMES": ["Duplicate column name(s) in custom columns: {}"],
    "FAILED_TO_CREATE_AGENT_AND_SCENARIOS": [
        "Failed to create agent and scenarios. Please try again."
    ],
    "FAILED_TO_PREFETCH_AGENT_DATA": [
        "Failed to prefetch agent data. Please try again."
    ],
    "FAILED_TO_GET_AGENT_DEFINITION": [
        "Failed to get agent definition. Please try again."
    ],
    "FAILED_TO_GET_EVAL_CONFIGS": ["Failed to get eval configs. Please try again."],
    "REPLAY_SESSION_NOT_FOUND": ["Replay session not found."],
    "FAILED_TO_LIST_REPLAY_SESSIONS": [
        "Failed to list replay sessions. Please try again."
    ],
    "FAILED_TO_GET_REPLAY_SESSION": ["Failed to get replay session. Please try again."],
    "FAILED_TO_CREATE_REPLAY_SESSION": [
        "Failed to create replay session. Please try again."
    ],
    "FAILED_TO_GENERATE_SCENARIO": ["Failed to generate scenario. Please try again."],
    ## LiteLLM error codes mapping
    "LITELLM_BAD_REQUEST": [
        "There seems to be an issue with your input. Please check the documentation from the provider or contact Future AGI support"
    ],
    "LITELLM_UNSUPPORTED_PARAMS": [
        "Unsupported params passed. Please check the params and try again."
    ],
    "LITELLM_CONTEXT_WINDOW_EXCEEDED": [
        "Context window exceeded. Please check the context window and try again."
    ],
    "LITELLM_CONTENT_POLICY_VIOLATION": [
        "Content policy violation. Please check the content and try again."
    ],
    "LITELLM_IMAGE_FETCH_ERROR": [
        "An error occured while fetching or processing images. Please check the image and try again."
    ],
    "LITELLM_INVALID_REQUEST": [
        "Invalid request. Please check the request and try again."
    ],
    "LITELLM_AUTHENTICATION_ERROR": [
        "Authentication error. Please check your respective provider API key"
    ],
    "LITELLM_PERMISSION_DENIED": [
        "Permission denied. Please check your respective provider permissions"
    ],
    "LITELLM_NOT_FOUND": [
        "Provider not found or invalid model passed. Please check the model and try again."
    ],
    "LITELLM_TIMEOUT": ["Request timed out"],
    "LITELLM_UNPROCESSABLE_ENTITY": [
        "Unprocessable entity. Please check the entity and try again."
    ],
    "LITELLM_RATE_LIMIT": [
        "Rate limit exceeded. Please upgrade your respective provider plan"
    ],
    "LITELLM_API_CONNECTION_ERROR": [
        "API connection error. Please check with your respective provider for any API issues."
    ],
    "LITELLM_API_ERROR": ["API error. Please check the API and try again."],
    "LITELLM_INTERNAL_SERVER_ERROR": [
        "An internal server error occurred from the provider."
    ],
    "LITELLM_SERVICE_UNAVAILABLE": [
        "Provider returned a service unavailable error. Please try again later."
    ],
    "LITELLM_API_RESPONSE_VALIDATION_ERROR": [
        "API response validation error. Please check the API response and try again."
    ],
    "LITELLM_BUDGET_EXCEEDED": [
        "Budget exceeded. Please upgrade your respective provider plan"
    ],
    "LITELLM_JSON_SCHEMA_VALIDATION_ERROR": [
        "Response does not match expected json schema. Please check the JSON schema or try again."
    ],
    "FAILED_TO_FETCH_DATA": ["Failed to fetch data. Please try again later."],
    "PROMPT_TRIAL_NOT_FOUND": ["The specified prompt trial was not found."],
    "FAILED_TO_OPTIMISE_PROMPT": [
        "Failed to Optimise Prompt. Please contact FutureAGI support."
    ],
    "SESSION_COMPARISON_FAILED_CHAT_SIM": [
        "Failed to compare session chat simulations. Please try again."
    ],
    "GRAPH_NOT_FOUND": ["Graph not found."],
    "FAILED_TO_LIST_GRAPHS": ["Failed to list graphs."],
    "FAILED_TO_CREATE_GRAPH": ["Failed to create graph."],
    "FAILED_TO_RETRIEVE_GRAPH": ["Failed to retrieve graph."],
    "FAILED_TO_UPDATE_GRAPH": ["Failed to update graph."],
    "FAILED_TO_DELETE_GRAPH": ["Failed to delete graph."],
    "FAILED_TO_LIST_VERSIONS": ["Failed to list versions."],
    "FAILED_TO_CREATE_VERSION": ["Failed to create version."],
    "VERSION_NOT_FOUND": ["Version not found."],
    "FAILED_TO_RETRIEVE_VERSION": ["Failed to retrieve version."],
    "ONLY_DRAFT_VERSIONS_UPDATABLE": ["Can only update draft versions."],
    "FAILED_TO_UPDATE_VERSION": ["Failed to update version."],
    "CANNOT_DELETE_ONLY_VERSION": ["Cannot delete the only version."],
    "CANNOT_DELETE_ACTIVE_VERSION": [
        "Cannot delete the active version. Activate another version first."
    ],
    "FAILED_TO_DELETE_VERSION": ["Failed to delete version."],
    "ONLY_INACTIVE_VERSIONS_ACTIVATABLE": ["Only inactive versions can be activated."],
    "FAILED_TO_ACTIVATE_VERSION": ["Failed to activate version."],
    "FAILED_TO_GET_REFERENCEABLE_GRAPHS": ["Failed to get referenceable graphs."],
    "GRAPHS_REFERENCED_BY_OTHER_GRAPHS": [
        "Cannot delete: some graphs are referenced by other graphs that are not being deleted."
    ],
    "NODE_TEMPLATE_NOT_FOUND": ["Node template not found."],
    "FAILED_TO_LIST_NODE_TEMPLATES": ["Failed to list node templates."],
    "FAILED_TO_RETRIEVE_NODE_TEMPLATE": ["Failed to retrieve node template."],
    "GRAPH_DATASET_NOT_FOUND": ["Graph dataset not found."],
    "FAILED_TO_GET_GRAPH_DATASET": ["Failed to retrieve graph dataset."],
    "NO_COLUMNS_EXIST": ["No columns exist. Activate a graph version first."],
    "FAILED_TO_CREATE_DATASET_ROW": ["Failed to create dataset row."],
    "CANNOT_DELETE_ALL_ROWS": ["Cannot delete all rows. At least one row must remain."],
    "FAILED_TO_DELETE_DATASET_ROWS": ["Failed to delete dataset rows."],
    "DATASET_ROWS_NOT_FOUND": ["Some rows were not found."],
    "CELL_NOT_FOUND": ["Cell not found."],
    "FAILED_TO_UPDATE_DATASET_CELL": ["Failed to update cell value."],
    "GRAPH_VERSION_NOT_FOUND_FOR_GRAPH": ["Graph version not found for this graph."],
    "GRAPH_VERSION_NOT_ACTIVE": ["Graph version must be active to execute."],
    "FAILED_TO_EXECUTE_DATASET_ROWS": ["Failed to execute dataset rows."],
    "FAILED_TO_LIST_EXECUTIONS": ["Failed to list executions."],
    "GRAPH_EXECUTION_NOT_FOUND": ["Graph execution not found."],
    "FAILED_TO_GET_EXECUTION_DETAIL": ["Failed to retrieve execution detail."],
    "NODE_EXECUTION_NOT_FOUND": ["Node execution not found."],
    "FAILED_TO_GET_NODE_EXECUTION_DETAIL": [
        "Failed to retrieve node execution detail."
    ],
    "NODE_NOT_FOUND": ["Node not found."],
    "PORT_NOT_FOUND": ["Port not found."],
    "NODE_CONNECTION_NOT_FOUND": ["Node connection not found."],
    "FAILED_TO_CREATE_NODE": ["Failed to create node."],
    "FAILED_TO_RETRIEVE_NODE": ["Failed to retrieve node."],
    "FAILED_TO_UPDATE_NODE": ["Failed to update node."],
    "FAILED_TO_DELETE_NODE": ["Failed to delete node."],
    "FAILED_TO_UPDATE_PORT": ["Failed to update port."],
    "FAILED_TO_CREATE_NODE_CONNECTION": ["Failed to create node connection."],
    "FAILED_TO_DELETE_NODE_CONNECTION": ["Failed to delete node connection."],
    "FAILED_TO_GET_EDGE_MAPPINGS": ["Failed to retrieve possible edge mappings"],
    "TEST_RUN_CODE_NODES_ONLY": ["Test runs are only available for code nodes."],
    "FAILED_TO_TEST_RUN_NODE": ["Failed to test-run node."],
    # RBAC
    "USER_NOT_IN_ORG": ["User is not part of any organization."],
    "NOT_ORG_MEMBER": ["You are not a member of this organization."],
    "INVITE_LEVEL_FORBIDDEN": ["You cannot invite users above your own role level."],
    "INVITE_WS_ACCESS_FORBIDDEN": [
        "You do not have workspace admin access to one or more specified workspaces."
    ],
    "INVITE_RESEND_WS_FORBIDDEN": [
        "You can only resend invites for workspaces you manage."
    ],
    "INVITE_LEVEL_SET_FORBIDDEN": [
        "You cannot set an invite level at or above your own level."
    ],
    "INVITE_CANCEL_WS_FORBIDDEN": [
        "You can only cancel invites for workspaces you manage."
    ],
    "INVITE_NOT_FOUND": ["Invite not found."],
    "WORKSPACE_NOT_FOUND": ["Workspace not found."],
    "WS_NOT_IN_ORG": ["Workspace not found in organization."],
    "MEMBER_NOT_IN_ORG": ["User is not a member of this organization."],
    "MEMBER_DEACTIVATED_ROLE_UPDATE": [
        "Cannot update role for a deactivated member. Reactivate them first."
    ],
    "ROLE_ASSIGN_FORBIDDEN": ["You cannot assign a role at or above your own level."],
    "LAST_OWNER_DEMOTE": ["Cannot demote the last owner of the organization."],
    "LAST_OWNER_REMOVE": ["Cannot remove the last owner of the organization."],
    "CANNOT_INVITE_SELF": ["You cannot invite yourself."],
    "CANNOT_INVITE_ADDRESS": ["This email address cannot be invited."],
    "ALREADY_ORG_MEMBER": ["is already an active member of this organization."],
    "CANNOT_REMOVE_SELF": ["You cannot remove yourself."],
    "CANNOT_REACTIVATE_SELF": ["You cannot reactivate yourself."],
    "REACTIVATE_LEVEL_FORBIDDEN": [
        "You cannot reactivate a user at or above your own level."
    ],
    "NO_DEACTIVATED_MEMBERSHIP": ["No deactivated membership found."],
    "INVITE_MEMBERSHIP_REMOVED": [
        "This user is no longer a member of this organization. An organization "
        "Admin can reactivate them or invite them again."
    ],
    "INVITE_PENDING_EXPIRED": [
        "This person's invitation has expired. Resend their organization invite, "
        "then add them to workspaces."
    ],
    "WS_ADMIN_REQUIRED": ["Workspace admin or organization admin access required."],
    "WS_ROLE_MODIFY_ORG_ADMIN": [
        "Cannot change workspace role for organization admins or owners. "
        "They automatically have workspace admin access."
    ],
    "WS_MEMBER_NOT_FOUND": ["User is not a member of this workspace."],
    "WS_ROLE_MODIFY_FORBIDDEN": [
        "You cannot modify the role of a member at or above your workspace level."
    ],
    "WS_ROLE_ASSIGN_FORBIDDEN": [
        "You cannot assign a workspace role at or above your own level."
    ],
    "CANNOT_REMOVE_SELF_FROM_WS": ["You cannot remove yourself from the workspace."],
    "CANNOT_REMOVE_ORG_ADMIN_FROM_WS": [
        "Cannot remove organization admins or owners from workspaces. "
        "They have automatic access to all workspaces."
    ],
    "CANNOT_REMOVE_LAST_WS": [
        "Cannot remove member from their only workspace. "
        "To remove them entirely, use 'Remove from organization' instead."
    ],
    "ANALYTICS_RUN_TEST_NOT_FOUND": ["Run test not found."],
    "ANALYTICS_EXECUTION_NOT_FOUND": ["Test execution not found."],
    "ANALYTICS_CALL_EXECUTION_NOT_FOUND": ["Call execution not found."],
    "ANALYTICS_METRICS_ERROR": ["Unable to fetch simulation metrics."],
    "ANALYTICS_RUNS_ERROR": ["Unable to fetch simulation runs."],
    "ANALYTICS_ERROR": ["Unable to fetch simulation analytics."],
    # Omega Hub error codes
    "OMEGA_HUB_CHECKER_NOT_CONFIGURED": [
        "The Hub checker is not configured. Nothing was stored.",
        "Configure OMEGA_HUB_CHECKER_TOKEN on the server.",
    ],
    # --- Omega Hub ---
    "OMEGA_HUB_UNAUTHENTICATED": [
        "Sign in to Future AGI to do this.",
        "Sign in, or send a Hub token in the X-Omega-Hub-Token header.",
    ],
    "OMEGA_HUB_FORBIDDEN": [
        "You are not allowed to do this.",
        "Ask an owner or admin of the publisher, or a Hub maintainer.",
    ],
    "OMEGA_HUB_NOT_FOUND": [
        "Nothing on the Omega Hub matches this reference.",
        "Check the publisher and name with omega hub search.",
    ],
    "OMEGA_HUB_GONE": [
        "This entry was removed from the Omega Hub.",
        "See the tombstone for the reason; run omega hub outdated in projects that use it.",
    ],
    "OMEGA_HUB_MOVED": [
        "This entry moved to a new reference.",
        "Use the reference in movedTo.",
    ],
    "OMEGA_HUB_INVALID": [
        "The request is not valid.",
        "Fix the fields named in the message and send it again.",
    ],
    "OMEGA_HUB_THROTTLED": [
        "Too many requests.",
        "Wait and try again later.",
    ],
    "OMEGA_HUB_TOKEN_SCOPE": [
        "A Hub token cannot be used for this request.",
        "Hub tokens can publish, read status and yank. Use the Future AGI app for everything else.",
    ],
    "OMEGA_HUB_LIKE_NEEDS_SESSION": [
        "Likes need a signed-in Future AGI browser session.",
        "Like the entry in the Future AGI app; API keys and Hub tokens cannot like.",
    ],
    "OMEGA_HUB_NOT_MAINTAINER": [
        "Only Omega Hub maintainers can do this.",
        "Ask a Hub maintainer.",
    ],
    "OMEGA_HUB_NOT_PUBLISHER_OWNER": [
        "You cannot act for this publisher.",
        "Use a publisher you own, or ask an owner or admin of its organisation.",
    ],
    "OMEGA_HUB_HANDLE_INVALID": [
        "A handle is 2-39 lowercase letters, digits and hyphens, starting with a letter.",
        "Choose another handle.",
    ],
    "OMEGA_HUB_HANDLE_RESERVED": [
        "This handle is reserved.",
        "Choose a handle without a reserved or trust word.",
    ],
    "OMEGA_HUB_HANDLE_TAKEN": [
        "This handle is taken or was used before.",
        "Choose another handle.",
    ],
    "OMEGA_HUB_DISPLAY_NAME_RESERVED": [
        "The display name uses a reserved trust word.",
        "Remove words such as official or verified from the display name.",
    ],
    "OMEGA_HUB_ONE_USER_PUBLISHER": [
        "You already have a user publisher.",
        "Use your existing publisher, or publish through an organisation publisher.",
    ],
    "OMEGA_HUB_PUBLISHER_SUSPENDED": [
        "This publisher is suspended.",
        "Reply to the moderation email to appeal.",
    ],
    "OMEGA_SESSION_VIEWER": [
        "Viewers cannot open Omega.",
        "Ask a workspace admin for member access.",
    ],
    "OMEGA_SESSION_THROTTLED": [
        "Too many Omega sign-ins in a minute.",
        "Wait for the time in Retry-After and try again.",
    ],
    "OMEGA_OBSERVE_TARGET_THROTTLED": [
        "Too many Observe target lookups for this API key.",
        "Wait for the time in Retry-After and try again.",
    ],
    # Platform-feature limits (model_hub/throttles.py), one per feature and
    # budget; {wait} is the Retry-After wait: "1 second" or "<N> seconds".
    "SMART_FILTER_USER_THROTTLED": [
        "You've used the smart filter a lot in the last minute. Try again in {wait}."
    ],
    "SMART_FILTER_ORGANIZATION_THROTTLED": [
        "Your organization has used the smart filter a lot in the last minute. "
        "Try again in {wait}."
    ],
    "AI_EVAL_WRITER_USER_THROTTLED": [
        "You've used the AI eval writer a lot in the last minute. Try again in {wait}."
    ],
    "AI_EVAL_WRITER_ORGANIZATION_THROTTLED": [
        "Your organization has used the AI eval writer a lot in the last minute. "
        "Try again in {wait}."
    ],
    "CODE_COLUMN_USER_THROTTLED": [
        "You've run custom code a lot in the last minute. Try again in {wait}."
    ],
    "CODE_COLUMN_ORGANIZATION_THROTTLED": [
        "Your organization has run custom code a lot in the last minute. "
        "Try again in {wait}."
    ],
    "OPTIMIZE_RUN_USER_THROTTLED": [
        "You've started a lot of Optimize runs in the last minute. Try again in {wait}."
    ],
    "OPTIMIZE_RUN_ORGANIZATION_THROTTLED": [
        "Your organization has started a lot of Optimize runs in the last minute. "
        "Try again in {wait}."
    ],
    "OMEGA_HUB_BUNDLE_TOO_LARGE": [
        "The upload is larger than 2 MiB.",
        "Remove large files and pack the folder again.",
    ],
    "OMEGA_HUB_BODY_TOO_LARGE": [
        "The request body is larger than this Hub endpoint accepts.",
        "Send a smaller body; the API reference lists each endpoint's limit.",
    ],
    "OMEGA_HUB_EMAIL_UNVERIFIED": [
        "Confirm your email address first.",
        "Likes, reports and new publishers need a confirmed email. Send yourself the link from the Hub and open it while signed in.",
    ],
    "OMEGA_HUB_EMAIL_LINK_INVALID": [
        "This confirmation link is not valid.",
        "Send a new link from the Hub and open the newest one while signed in as the account it was sent to.",
    ],
    "OMEGA_HUB_EMAIL_LINK_EXPIRED": [
        "This confirmation link has expired.",
        "Links last 24 hours. Send a new one from the Hub.",
    ],
    "OMEGA_HUB_BUNDLE_TYPE": [
        "The upload must be a .tar.gz or .zip file.",
        "Pack the folder that holds omega.hub.json as .tar.gz or .zip.",
    ],
    "OMEGA_HUB_TOO_MANY_OPEN": [
        "This publisher already has 3 submissions waiting for checks.",
        "Wait for the open checks to finish.",
    ],
    "OMEGA_HUB_DAILY_LIMIT": [
        "This publisher reached 10 submissions today.",
        "Try again tomorrow.",
    ],
    "OMEGA_HUB_CHANNEL_NOT_ALLOWED": [
        "The github channel is only for the Official publisher.",
        "Publish with channel cli or web.",
    ],
    "OMEGA_HUB_VERSION_EXISTS": [
        "This version is already published for this entry.",
        "Bump version in omega.hub.json and publish again.",
    ],
    "OMEGA_HUB_REF_TAKEN": [
        "This reference exists, existed or is reserved.",
        "Choose another publisher or name.",
    ],
    "OMEGA_HUB_BAD_STATE": [
        "The submission is not in a state that allows this.",
        "Reload the submission and check its status.",
    ],
    "OMEGA_HUB_SELF_APPROVAL": [
        "You cannot approve your own submission.",
        "Another maintainer has to review it.",
    ],
    "OMEGA_HUB_RULES_CHANGED": [
        "The Hub rules changed since this form was loaded.",
        "Reload the review page and complete the current checklist.",
    ],
    "OMEGA_HUB_CHECKLIST_INCOMPLETE": [
        "Every checklist item must be ticked to approve.",
        "Tick each item, or request changes.",
    ],
    "OMEGA_HUB_FLAGS_UNACKNOWLEDGED": [
        "Every flagged finding must be acknowledged to approve.",
        "Acknowledge each flag id in acknowledgedFlags.",
    ],
    "OMEGA_HUB_DISCLOSURE_REQUIRED": [
        "Approving needs a confirmed disclosure.",
        "Confirm or rewrite the five disclosure parts and the summary.",
    ],
    "OMEGA_HUB_DISCLOSURE_INVALID": [
        "The disclosure is not in the required shape.",
        "Give summary (20-200 characters) and network, files, shell, background and credentials (4-300 each).",
    ],
    "OMEGA_HUB_DISCLOSURE_GAP": [
        "A disclosure part is empty while the checks observed something for it.",
        "Describe what the checks observed in that part.",
    ],
    "OMEGA_HUB_REASON_LENGTH": [
        "A reason must be 20 to 2,000 characters.",
        "Write a reason the submitter can act on.",
    ],
    "OMEGA_HUB_NOTES_INVALID": [
        "Change notes are allowed only when requesting changes, at most 30, each with a file and a note of at most 500 characters.",
        "Fix the notes and send the decision again.",
    ],
    "OMEGA_HUB_CHECKS_NOT_PASSED": [
        "The latest automated checks did not pass.",
        "Re-run the checks, or request changes.",
    ],
    "OMEGA_HUB_REVIEW_LOCKED": [
        "Another maintainer is reviewing this submission.",
        "Take over the review explicitly if you need to.",
    ],
    "OMEGA_HUB_CHECKER_DISABLED": [
        "The checker endpoints are not configured.",
        "Set OMEGA_HUB_CHECKER_TOKEN on the server.",
    ],
    "OMEGA_HUB_CHECKER_AUTH": [
        "The checker token is missing or wrong.",
        "Send X-Omega-Hub-Checker-Token.",
    ],
    "OMEGA_HUB_LEASE_LOST": [
        "This check job is not leased to this checker.",
        "Claim a new job.",
    ],
    "OMEGA_HUB_BUNDLE_MISMATCH": [
        "The bundle does not match the report.",
        "Re-run the check job.",
    ],
    "OMEGA_HUB_REPORT_INVALID": [
        "The check report is not valid.",
        "Send an omega-hub-check-report/v1 document.",
    ],
    "OMEGA_HUB_APPEAL_SELF": [
        "You made the original decision, so another maintainer must handle the appeal.",
        "Ask another maintainer.",
    ],
    "OMEGA_HUB_PICKS_FULL": [
        "There are already 6 picks this week.",
        "Remove a pick first.",
    ],
    "OMEGA_HUB_AVATAR_INVALID": [
        "An avatar must be a PNG or JPEG of at most 256 KiB.",
        "Upload a smaller PNG or JPEG.",
    ],
    "OMEGA_HUB_SESSION_REQUIRED": [
        "An organisation API key cannot act on the Omega Hub; it stands for no one person.",
        "Sign in to the Future AGI app, or use a Hub token for one publisher (omega hub login).",
    ],
    "AGENTCC_KEY_METADATA_RESERVED": [
        "These metadata keys are reserved for the platform and cannot be set "
        "on an API key: {}."
    ],
    "KEY_LIMIT_NOT_ENFORCED": [
        "These API key settings are not enforced by the gateway yet, so "
        "they cannot be set: {}."
    ],
    "AGENTCC_KEY_DELETE_GATEWAY_UNREACHABLE": [
        "The API key was revoked but not deleted: the gateway could not revoke "
        "it, so it keeps working there until the gateway's next key sync or "
        "restart. Delete it again once the gateway is reachable."
    ],
    # Webhooks (webhooks/api_errors.py holds the same copy; DESIGN.md section 10).
    "WEBHOOK_URL_NOT_HTTPS": ["Webhook URLs must use HTTPS."],
    "WEBHOOK_URL_INVALID": [
        "Use a host name or a standard IP address, with no user name, password or fragment."
    ],
    "WEBHOOK_URL_UNSAFE_ADDRESS": [
        "This URL points to a private, local or internal address. Private, local and cloud metadata addresses are blocked."
    ],
    "WEBHOOK_HOST_NOT_ALLOWED": ["This host is not in the allowed hosts for webhooks."],
    "WEBHOOK_HEADER_RESERVED": [
        "This header name is reserved: Future AGI sets it on every request."
    ],
    "WEBHOOK_HEADER_INVALID": [
        "Headers need RFC 7230 token names and values without control characters: at most 20, 4 KB in total."
    ],
    "WEBHOOK_SECRET_INVALID": [
        "A signing secret is whsec_ followed by the base64 of 24 to 64 bytes."
    ],
    "WEBHOOK_EVENT_TYPE_UNKNOWN": [
        "This event type is not in the webhooks event catalog."
    ],
    "WEBHOOK_FILTER_INVALID": ["This filter is not valid for the event type."],
    "WEBHOOK_ENDPOINT_LIMIT": ["You have reached the limit of webhooks here."],
    "WEBHOOK_ENDPOINT_DISABLED": ["Turn this webhook on first."],
    "WEBHOOK_BODY_EXPIRED": [
        "This delivery is older than 30 days, so its body is no longer kept."
    ],
    "WEBHOOK_PAYLOAD_FULL_NOT_ALLOWED": [
        "Your organization doesn't allow prompt text in webhooks. An org admin can change this."
    ],
    "WEBHOOK_RATE_LIMITED": [
        "Too many webhook changes in a short time. Wait a moment and try again."
    ],
    "WEBHOOK_TEST_RATE_LIMITED": ["Wait a moment before sending another test."],
    "WEBHOOK_LISTEN_EXPIRED": ["This listen session has expired."],
    "WEBHOOK_KIND_UNAVAILABLE": ["Only HTTPS endpoints can be created here."],
    "WEBHOOK_SENDING_OFF": ["Sending is off on this install, so a test can't be sent."],
    "WEBHOOK_KEYS_MISSING": [
        "Webhooks can't store URLs or secrets on this install yet: WEBHOOKS_ENCRYPTION_KEYS is not set."
    ],
    "WEBHOOK_DELIVERY_IN_FLIGHT": [
        "This delivery is being sent right now. Try again in a moment."
    ],
    "WEBHOOK_DELIVERY_NOT_REDELIVERABLE": [
        "A cancelled delivery can't be redelivered."
    ],
    "WEBHOOK_BULK_TOO_LARGE": [
        "A bulk redelivery takes at most 1,000 deliveries. Narrow the filter."
    ],
    "WEBHOOK_NAME_TAKEN": ["A webhook with this name already exists here."],
    "WEBHOOK_POLICY_INVALID": [
        "A workspace can narrow the organization's allowed hosts, never widen them."
    ],
    "WEBHOOK_NOT_FOUND": ["Not found."],
    "WEBHOOK_FORBIDDEN": ["You don't have permission to do this with webhooks."],
}


def get_error_message(code, index=0):
    try:
        return f"{err_dict.get(code)[index]}"
    except TypeError:
        return "An unknown error occurred."


# ── One key: managed (Future AGI credits) refusals ──────────────────────────
# The gateway's credit, budget and billing
# refusals are keyed on error.code (never error.type). They are matched before
# the generic substring and 429 rules below, so a budget refusal is never shown
# as a retryable rate limit and a credit refusal is never FREE_TIER_LIMIT.
# Errors without one of these codes keep their existing classification.
# The copy avoids the words the generic rules match ("insufficient", "rate
# limit", "429"), so normalising a message twice keeps its meaning.
MANAGED_REFUSAL_ERROR_CODES = {
    "MANAGED_CREDITS_EXHAUSTED": [
        "Not enough credits for this model; add credits or use your own key"
    ],
    "MANAGED_CREDITS_INSUFFICIENT": [
        "Not enough credits for this model; add credits or use your own key"
    ],
    "MANAGED_CREDITS_INSUFFICIENT_AMOUNTS": [
        "Not enough Future AGI credits for this request: it needs ${required} "
        "and ${available} is available. Add credits on the Billing page, or use "
        "your own provider keys."
    ],
    "MANAGED_CREDITS_IN_FLIGHT": [
        "Other requests are holding your Future AGI credits right now. "
        "Try again in a few seconds."
    ],
    "MANAGED_AGENT_BUDGET_EXHAUSTED": [
        "This run has used its budget. Raise the run budget to continue."
    ],
    "MANAGED_BUDGET_EXCEEDED": [
        "A spending budget for this request has been reached. Raise or remove "
        "the budget to continue."
    ],
    "MANAGED_ORG_BUDGET_EXCEEDED": [
        "Your organization's spending budget has been reached. An admin can "
        "raise or remove it in budget settings."
    ],
    "MANAGED_SPEND_VELOCITY": [
        "Future AGI credits are being spent too quickly. Slow down and try "
        "again shortly."
    ],
    "MANAGED_BILLING_UNAVAILABLE": [
        "Billing is temporarily unavailable, so this request was not run. "
        "Try again shortly."
    ],
    # The same refusal for a call that was already sent: its reservation was
    # charged, so it must not be told it was not run.
    "MANAGED_BILLING_UNAVAILABLE_AFTER_DISPATCH": [
        "Billing became unavailable after this request was sent, so it may have "
        "run and its Future AGI credits were charged. Check the result before "
        "you try again."
    ],
    # A backoff refusal (in-flight credits, spend velocity, rate limit) for a
    # call that was already sent and charged once: never "try again in a few
    # seconds", which would charge again.
    "MANAGED_REFUSED_AFTER_DISPATCH": [
        "This request was refused after it was sent, so it may have run and "
        "its Future AGI credits were charged. Check the result before you try "
        "again."
    ],
    "MANAGED_FAILED_AFTER_DISPATCH": [
        "This request failed after it was sent, so it may have run and its "
        "Future AGI credits were charged. Check the result before you try again."
    ],
    "MANAGED_CALL_ALREADY_COMPLETED": [
        "This call already ran or was refused and will not be sent again."
    ],
    "MANAGED_OUTCOME_PENDING_RECONCILE": [
        "This request's outcome is being reconciled. Its credit hold remains open; "
        "any charge will match the provider's usage record, up to the held amount. "
        "Do not automatically retry this request."
    ],
    "MANAGED_SETTLEMENT_UNKNOWN": [
        "The model call finished, but its Future AGI credit charge is not yet confirmed. "
        "The charge is being reconciled; do not automatically retry this request."
    ],
    "MANAGED_REFUSED_NOT_CHARGED": [
        "The gateway refused this request; it was not run or charged."
    ],
    "MANAGED_MODEL_NOT_AVAILABLE": [
        "This model is not available with Future AGI credits."
    ],
}

err_dict.update(MANAGED_REFUSAL_ERROR_CODES)

# Display mappings for the managed refusal contract only. Never use this table
# as billing/dispatch evidence.
# Source binding: d990a957da25bb121707408ccf0c14eeabeaa6ca2cae0320df2c78f4ad3768dd
MANAGED_REFUSAL_CONTRACT = {
    (402, "managed_credits_exhausted"): {
        "type": "payment_required",
        "types": ("payment_required",),
        "category": "out_of_credits",
        "message_key": "MANAGED_CREDITS_EXHAUSTED",
        "retry": "never",
        "remedy": "add_credits",
    },
    (402, "managed_credits_insufficient"): {
        "type": "payment_required",
        "types": ("payment_required",),
        "category": "out_of_credits",
        "message_key": "MANAGED_CREDITS_INSUFFICIENT",
        "retry": "in_flight",
        "remedy": "add_credits",
    },
    (402, "agent_budget_exhausted"): {
        "type": "payment_required",
        "types": ("payment_required",),
        "category": "agent_budget",
        "message_key": "MANAGED_AGENT_BUDGET_EXHAUSTED",
        "retry": "never",
        "remedy": "raise_run_budget",
    },
    (429, "budget_exceeded"): {
        "type": "rate_limit_error",
        "types": ("rate_limit_error",),
        "category": "budget_limit",
        "message_key": "MANAGED_BUDGET_EXCEEDED",
        "retry": "never",
        "remedy": "contact_admin",
    },
    (429, "org_budget_exceeded"): {
        "type": "rate_limit_error",
        "types": ("rate_limit_error",),
        "category": "budget_limit",
        "message_key": "MANAGED_ORG_BUDGET_EXCEEDED",
        "retry": "never",
        "remedy": "contact_admin",
    },
    (429, "managed_spend_velocity"): {
        "type": "rate_limit_error",
        "types": ("rate_limit_error",),
        "category": "rate_limit",
        "message_key": "MANAGED_SPEND_VELOCITY",
        "retry": "window",
        "remedy": "contact_admin",
    },
    (429, "rate_limit_exceeded"): {
        "type": "rate_limit_error",
        "types": ("rate_limit_error",),
        "category": "rate_limit",
        "message_key": "MANAGED_RATE_LIMIT",
        "retry": "after",
        "remedy": "check_limit",
    },
    (503, "managed_billing_unavailable"): {
        "type": "server_error",
        "types": ("server_error",),
        "category": "billing_unavailable",
        "message_key": "MANAGED_BILLING_UNAVAILABLE",
        "retry": "after",
        "remedy": "contact_operator",
    },
    (403, "managed_not_enabled"): {
        "type": "permission_error",
        "types": ("permission_error",),
        "category": "permission",
        "message_key": "MANAGED_CREDITS_OFF",
        "retry": "never",
        "remedy": "enable_credits",
    },
    (403, "managed_model_not_allowed"): {
        "type": "permission_error",
        "types": ("permission_error",),
        "category": "permission",
        "message_key": "MANAGED_MODEL_NOT_PERMITTED",
        "retry": "never",
        "remedy": "choose_allowed_model",
    },
    (403, "billing_mode_restricted"): {
        "type": "permission_error",
        "types": ("permission_error",),
        "category": "permission",
        "message_key": "MANAGED_BILLING_RESTRICTED",
        "retry": "never",
        "remedy": "check_access",
    },
    (403, "permission_denied"): {
        "type": "permission_error",
        "types": ("permission_error",),
        "category": "permission",
        "message_key": "MANAGED_PERMISSION_DENIED",
        "retry": "never",
        "remedy": "check_access",
    },
    (403, "future_agi_credits_off"): {
        "type": "permission_error",
        "types": ("permission_error",),
        "category": "permission",
        "message_key": "MANAGED_CREDITS_OFF",
        "retry": "never",
        "remedy": "enable_credits",
    },
    (401, "invalid_api_key"): {
        "type": "authentication_error",
        "types": ("authentication_error",),
        "category": "invalid_key",
        "message_key": "MANAGED_INVALID_GATEWAY_KEY",
        "retry": "never",
        "remedy": "rotate_gateway_key",
    },
    (402, "agent_call_cap_exceeded"): {
        "type": "payment_required",
        "types": ("payment_required",),
        "category": "agent_budget",
        "message_key": "MANAGED_CALL_CAP",
        "retry": "never",
        "remedy": "lower_max_tokens",
    },
    (402, "call_cap_unenforceable"): {
        "type": "payment_required",
        "types": ("invalid_request_error", "payment_required"),
        "category": "agent_budget",
        "message_key": "MANAGED_CAP_UNENFORCEABLE",
        "retry": "never",
        "remedy": "use_priced_model",
    },
    (402, "agent_run_stopped"): {
        "type": "payment_required",
        "types": ("payment_required",),
        "category": "agent_budget",
        "message_key": "MANAGED_RUN_STOPPED",
        "retry": "never",
        "remedy": "start_new_run",
    },
    (503, "budget_state_unavailable"): {
        "type": "server_error",
        "types": ("invalid_request_error", "server_error"),
        "category": "billing_unavailable",
        "message_key": "MANAGED_BUDGET_STATE_UNAVAILABLE",
        "retry": "after",
        "remedy": "contact_admin",
    },
    (402, "managed_spend_paused"): {
        "type": "payment_required",
        "types": ("payment_required",),
        "category": "budget_limit",
        "message_key": "MANAGED_SPEND_PAUSED",
        "retry": "never",
        "remedy": "contact_admin",
    },
    (402, "payment_required"): {
        "type": "insufficient_credits",
        "types": ("insufficient_credits",),
        "category": "out_of_credits",
        "message_key": "MANAGED_KEY_PAYMENT_REQUIRED",
        "retry": "never",
        "remedy": "top_up_key",
    },
    (429, "budget_throttled"): {
        "type": "rate_limit_error",
        "types": ("rate_limit_error",),
        "category": "rate_limit",
        "message_key": "MANAGED_BUDGET_THROTTLED",
        "retry": "after",
        "remedy": "check_limit",
    },
    (503, "key_list_not_loaded"): {
        "type": "server_error",
        "types": ("server_error",),
        "category": "generic",
        "message_key": "MANAGED_KEY_LIST_UNAVAILABLE",
        "retry": "after",
        "remedy": "contact_operator",
    },
    (403, "model_not_permitted"): {
        "type": "permission_error",
        "types": ("permission_error",),
        "category": "permission",
        "message_key": "MANAGED_MODEL_NOT_PERMITTED",
        "retry": "never",
        "remedy": "choose_allowed_model",
    },
    (403, "managed_router_unbounded"): {
        "type": "permission_error",
        "types": ("permission_error",),
        "category": "permission",
        "message_key": "MANAGED_ROUTER_UNBOUNDED",
        "retry": "never",
        "remedy": "use_priced_model",
    },
    (400, "unsupported_field_for_managed"): {
        "type": "invalid_request_error",
        "types": ("invalid_request_error",),
        "category": "generic",
        "message_key": "MANAGED_UNSUPPORTED_FIELD",
        "retry": "never",
        "remedy": "correct_request",
    },
    (400, "unsupported_routing_field"): {
        "type": "invalid_request_error",
        "types": ("invalid_request_error",),
        "category": "generic",
        "message_key": "MANAGED_UNSUPPORTED_ROUTING_FIELD",
        "retry": "never",
        "remedy": "correct_request",
    },
    (403, "key_scope_denied"): {
        "type": "permission_error",
        "types": ("permission_error",),
        "category": "permission",
        "message_key": "MANAGED_KEY_SCOPE_DENIED",
        "retry": "never",
        "remedy": "check_access",
    },
    (402, "agent_key_budget_exhausted"): {
        "type": "payment_required",
        "types": ("payment_required",),
        "category": "agent_budget",
        "message_key": "MANAGED_AGENT_KEY_BUDGET",
        "retry": "never",
        "remedy": "raise_key_budget",
    },
    (429, "token_rate_limit_exceeded"): {
        "type": "rate_limit_error",
        "types": ("rate_limit_error",),
        "category": "rate_limit",
        "message_key": "MANAGED_TOKEN_LIMIT",
        "retry": "after",
        "remedy": "check_limit",
    },
    (429, "usage_paused"): {
        "type": "rate_limit_error",
        "types": ("rate_limit_error",),
        "category": "budget_limit",
        "message_key": "MANAGED_USAGE_PAUSED",
        "retry": "never",
        "remedy": "contact_admin",
    },
    (429, "quota_exceeded"): {
        "type": "rate_limit_error",
        "types": ("rate_limit_error",),
        "category": "budget_limit",
        "message_key": "MANAGED_QUOTA_EXCEEDED",
        "retry": "never",
        "remedy": "increase_quota",
    },
    (400, "usage_unavailable"): {
        "type": "invalid_request_error",
        "types": ("invalid_request_error",),
        "category": "generic",
        "message_key": "MANAGED_USAGE_UNAVAILABLE",
        "retry": "never",
        "remedy": "remove_background",
    },
    (503, "provider_busy"): {
        "type": "server_error",
        "types": ("server_error",),
        "category": "generic",
        "message_key": "MANAGED_PROVIDER_BUSY",
        "retry": "after",
        "remedy": "wait_for_slot",
    },
    (409, "idempotency_in_progress"): {
        "type": "invalid_request_error",
        "types": ("invalid_request_error",),
        "category": "generic",
        "message_key": "MANAGED_IDEMPOTENCY_IN_PROGRESS",
        "retry": "after",
        "remedy": "keep_idempotency_key",
    },
    (409, "idempotency_stream_not_replayable"): {
        "type": "invalid_request_error",
        "types": ("invalid_request_error",),
        "category": "generic",
        "message_key": "MANAGED_IDEMPOTENCY_OUTCOME_UNKNOWN",
        "retry": "never",
        "remedy": "check_outcome",
    },
    (409, "idempotency_response_not_replayable"): {
        "type": "invalid_request_error",
        "types": ("invalid_request_error",),
        "category": "generic",
        "message_key": "MANAGED_IDEMPOTENCY_OUTCOME_UNKNOWN",
        "retry": "never",
        "remedy": "check_outcome",
    },
    (503, "idempotency_unavailable"): {
        "type": "server_error",
        "types": ("server_error",),
        "category": "generic",
        "message_key": "MANAGED_IDEMPOTENCY_OUTCOME_UNKNOWN",
        "retry": "same_key",
        "remedy": "keep_idempotency_key",
    },
    (400, "idempotency_key_required"): {
        "type": "invalid_request_error",
        "types": ("invalid_request_error",),
        "category": "generic",
        "message_key": "MANAGED_REFUSAL_UNKNOWN",
        "retry": "never",
        "remedy": "contact_operator",
    },
    (400, "invalid_json"): {
        "type": "invalid_request_error",
        "types": ("invalid_request_error",),
        "category": "generic",
        "message_key": "MANAGED_REFUSAL_UNKNOWN",
        "retry": "never",
        "remedy": "contact_operator",
    },
    (422, "idempotency_key_reused"): {
        "type": "invalid_request_error",
        "types": ("invalid_request_error",),
        "category": "generic",
        "message_key": "MANAGED_IDEMPOTENCY_KEY_REUSED",
        "retry": "never",
        "remedy": "new_idempotency_key",
    },
    (404, "managed_models_disabled"): {
        "type": "not_found",
        "types": ("not_found",),
        "category": "generic",
        "message_key": "MANAGED_MODELS_DISABLED",
        "retry": "never",
        "remedy": "contact_operator",
    },
    (400, "deferred_run_unavailable"): {
        "type": "invalid_request_error",
        "types": ("invalid_request_error",),
        "category": "generic",
        "message_key": "MANAGED_DEFERRED_UNAVAILABLE",
        "retry": "never",
        "remedy": "send_synchronously",
    },
    (404, "model_not_found"): {
        "type": "not_found",
        "types": ("not_found",),
        "category": "generic",
        "message_key": "MANAGED_MODEL_NOT_FOUND",
        "retry": "never",
        "remedy": "choose_model",
    },
    (504, "gateway_timeout"): {
        "type": "gateway_timeout",
        "types": ("gateway_timeout",),
        "category": "generic",
        "message_key": "MANAGED_GATEWAY_TIMEOUT",
        "retry": "never",
        "remedy": "check_outcome",
    },
    (410, "model_expired"): {
        "type": "not_found",
        "types": ("not_found",),
        "category": "generic",
        "message_key": "MANAGED_MODEL_EXPIRED",
        "retry": "never",
        "remedy": "choose_model",
    },
    (404, "no_provider_matches"): {
        "type": "not_found",
        "types": ("not_found",),
        "category": "generic",
        "message_key": "MANAGED_NO_PROVIDER_MATCHES",
        "retry": "never",
        "remedy": "correct_routing",
    },
    (400, "provider_preference_unavailable"): {
        "type": "invalid_request_error",
        "types": ("invalid_request_error",),
        "category": "generic",
        "message_key": "MANAGED_PROVIDER_PREFERENCE_UNAVAILABLE",
        "retry": "never",
        "remedy": "correct_routing",
    },
    (400, "model_ambiguous"): {
        "type": "invalid_request_error",
        "types": ("invalid_request_error",),
        "category": "generic",
        "message_key": "MANAGED_MODEL_AMBIGUOUS",
        "retry": "never",
        "remedy": "choose_model",
    },
    (400, "no_auto_candidate"): {
        "type": "invalid_request_error",
        "types": ("invalid_request_error",),
        "category": "generic",
        "message_key": "MANAGED_NO_AUTO_CANDIDATE",
        "retry": "never",
        "remedy": "choose_model",
    },
    (400, "omega_default_unroutable"): {
        "type": "invalid_request_error",
        "types": ("invalid_request_error",),
        "category": "generic",
        "message_key": "MANAGED_DEFAULT_UNROUTABLE",
        "retry": "never",
        "remedy": "configure_route",
    },
    (400, "route_hint_unsupported"): {
        "type": "invalid_request_error",
        "types": ("invalid_request_error",),
        "category": "generic",
        "message_key": "MANAGED_ROUTE_HINT_UNSUPPORTED",
        "retry": "never",
        "remedy": "correct_request",
    },
    (400, "routing_field_not_yet_supported"): {
        "type": "invalid_request_error",
        "types": ("invalid_request_error",),
        "category": "generic",
        "message_key": "MANAGED_ROUTING_FIELD_UNSUPPORTED",
        "retry": "never",
        "remedy": "correct_request",
    },
    (400, "invalid_provider_preference"): {
        "type": "invalid_request_error",
        "types": ("invalid_request_error",),
        "category": "generic",
        "message_key": "MANAGED_INVALID_PROVIDER_PREFERENCE",
        "retry": "never",
        "remedy": "correct_request",
    },
    (400, "invalid_routing_field"): {
        "type": "invalid_request_error",
        "types": ("invalid_request_error",),
        "category": "generic",
        "message_key": "MANAGED_INVALID_ROUTING_FIELD",
        "retry": "never",
        "remedy": "correct_request",
    },
    (400, "extra_body_conflict"): {
        "type": "invalid_request_error",
        "types": ("invalid_request_error",),
        "category": "generic",
        "message_key": "MANAGED_EXTRA_BODY_CONFLICT",
        "retry": "never",
        "remedy": "correct_request",
    },
    (400, "invalid_extra_body"): {
        "type": "invalid_request_error",
        "types": ("invalid_request_error",),
        "category": "generic",
        "message_key": "MANAGED_INVALID_EXTRA_BODY",
        "retry": "never",
        "remedy": "correct_request",
    },
    (404, "provider_not_found"): {
        "type": "not_found",
        "types": ("not_found",),
        "category": "generic",
        "message_key": "MANAGED_PROVIDER_NOT_FOUND",
        "retry": "never",
        "remedy": "correct_routing",
    },
}
# The platform-feature limits' own 429 (model_hub/throttles.py), in the shape of
# the table above but kept apart from it: that table is bound to the gateway's
# contract and feeds model_route.REFUSAL_CONTRACT and the managed-code
# classifiers, which must never read a local limit as a gateway refusal. The
# message differs by feature and budget, so the throttle sets it (its
# ``messages`` keys in err_dict) and the row carries no message_key.
PLATFORM_LIMIT_CONTRACT = {
    (429, "throttled"): {
        "type": "rate_limit",
        "types": ("rate_limit",),
        "category": "rate_limit",
        "retry": "after",
        "remedy": "retry",
    },
}
MANAGED_REFUSAL_METADATA = {
    "managed_credits_exhausted": {
        "limit_source": ("enum", ("agentcc_credits",)),
        "remedy_hint": ("enum", ("add_credits",)),
        "resets_at": ("timestamp", None),
        "scope": ("enum", ("org",)),
        "required_usd": ("amount", None),
        "available_usd": ("amount", None),
    },
    "managed_credits_insufficient": {
        "limit_source": ("enum", ("agentcc_credits", "agentcc_in_flight")),
        "remedy_hint": ("enum", ("add_credits", "retry")),
        "resets_at": ("timestamp", None),
        "scope": ("enum", ("org",)),
        "required_usd": ("amount", None),
        "available_usd": ("amount", None),
    },
    "agent_budget_exhausted": {
        "limit_source": ("enum", ("agentcc_agent_budget",)),
        "remedy_hint": ("enum", ("raise_run_budget",)),
        "resets_at": ("timestamp", None),
        "available_usd": ("amount", None),
        "scope": ("token", None),
        "required_usd": ("amount", None),
        "cap_scope": ("enum", ("agent", "key")),
        "cap_ref": ("token", None),
        "cap_kind": ("enum", ("daily", "run")),
        "policy_revision": ("integer", None),
    },
    "org_budget_exceeded": {
        "cap_scope": ("enum", ("agent", "key")),
        "cap_ref": ("token", None),
        "cap_kind": ("enum", ("daily", "run")),
        "policy_revision": ("integer", None),
    },
    "managed_spend_velocity": {
        "limit_source": ("enum", ("agentcc_spend_guard",)),
        "remedy_hint": ("enum", ("retry",)),
        "resets_at": ("timestamp", None),
        "scope": ("token", None),
        "reason": ("token", None),
    },
    "managed_billing_unavailable": {
        "reason": ("token", None),
        "remedy_hint": ("enum", ("retry",)),
    },
    "invalid_api_key": {"reason": ("token", None)},
    "agent_call_cap_exceeded": {
        "limit_source": ("enum", ("agentcc_call_cap",)),
        "remedy_hint": ("enum", ("lower_max_tokens",)),
        "resets_at": ("timestamp", None),
        "required_usd": ("amount", None),
        "available_usd": ("amount", None),
        "scope": ("token", None),
    },
    "call_cap_unenforceable": {
        "limit_source": ("enum", ("agentcc_call_cap",)),
        "remedy_hint": ("enum", ("use_priced_model",)),
        "resets_at": ("timestamp", None),
        "scope": ("token", None),
        "cap_scope": ("enum", ("agent", "key")),
        "cap_ref": ("token", None),
        "cap_kind": ("enum", ("daily", "run")),
        "policy_revision": ("integer", None),
    },
    "agent_run_stopped": {
        "limit_source": ("enum", ("agentcc_run_stop",)),
        "remedy_hint": ("enum", ("start_new_run",)),
        "resets_at": ("timestamp", None),
        "scope": ("token", None),
        "reason": ("token", None),
    },
    "budget_state_unavailable": {
        "remedy_hint": ("enum", ("retry",)),
        "scope": ("token", None),
        "reason": ("token", None),
        "cap_scope": ("enum", ("agent", "key")),
        "cap_ref": ("token", None),
        "cap_kind": ("enum", ("daily", "run")),
        "policy_revision": ("integer", None),
    },
    "managed_spend_paused": {
        "limit_source": ("enum", ("agentcc_budget",)),
        "remedy_hint": ("enum", ("contact_admin", "raise_budget")),
        "resets_at": ("timestamp", None),
        "scope": ("enum", ("org",)),
    },
    "model_not_permitted": {"reason": ("token", None)},
    "agent_key_budget_exhausted": {
        "limit_source": ("enum", ("agentcc_key_limit",)),
        "remedy_hint": ("enum", ("raise_key_budget",)),
        "resets_at": ("timestamp", None),
        "scope": ("token", None),
        "available_usd": ("amount", None),
    },
    "model_not_found": {"suggestions": ("models", 3)},
    "model_expired": {"reason": ("token", None)},
    "no_provider_matches": {"reason": ("token", None)},
    "provider_preference_unavailable": {"reason": ("token", None)},
    "omega_default_unroutable": {
        "remedy_hint": ("token", None),
        "model_alias_requested": ("token", None),
    },
}
MANAGED_REFUSAL_PARAM_CODES = frozenset(
    [
        "extra_body_conflict",
        "invalid_extra_body",
        "invalid_provider_preference",
        "invalid_routing_field",
        "omega_default_unroutable",
        "rate_limit_exceeded",
        "routing_field_not_yet_supported",
        "token_rate_limit_exceeded",
        "unsupported_field_for_managed",
        "unsupported_routing_field",
    ]
)
MANAGED_REFUSAL_ERROR_CODES.update(
    {
        "MANAGED_SPEND_VELOCITY": [
            "This request reached a spending control. Ask an administrator to check the "
            "applicable limit before sending it again."
        ],
        "MANAGED_RATE_LIMIT": [
            "Too many requests are being sent. Check the request limit before sending another "
            "request."
        ],
        "MANAGED_BILLING_UNAVAILABLE": [
            "Billing is temporarily unavailable. If the problem continues, contact your "
            "operator."
        ],
        "MANAGED_PERMISSION_DENIED": [
            "Access to this request was denied. Check your access policy or ask an "
            "administrator for permission."
        ],
        "MANAGED_BILLING_RESTRICTED": [
            "Managed billing is restricted for this organization. Check your access policy "
            "or ask an administrator for permission."
        ],
        "MANAGED_CREDITS_OFF": [
            "Future AGI credits are turned off. An organization Owner or Admin can turn them on "
            "in Gateway Models, or add an own provider key in Gateway Providers."
        ],
        "MANAGED_INVALID_GATEWAY_KEY": [
            "The gateway API key is invalid. Create or rotate it in Gateway API Keys "
            "and use the authentication header supported by this endpoint. Build Keys "
            "and provider keys are not gateway API keys."
        ],
        "MANAGED_CALL_CAP": [
            "This request exceeds its call budget. Lower max_tokens, choose a cheaper model, or "
            "ask an administrator to raise the cap."
        ],
        "MANAGED_CAP_UNENFORCEABLE": [
            "This request cannot be bounded by its call cap. Choose a priced model with "
            "an enforceable bound or ask an administrator to correct the cap policy."
        ],
        # The Console's agent_run_stopped body (managedRefusalRows.js) is the
        # same text after "This run was stopped. ", word for word.
        "MANAGED_RUN_STOPPED": [
            "This run was stopped. Start a new run in a new run scope. Send a new "
            "x-agentcc-budget-scope header if the run sends one, else a new "
            "x-agentcc-run-id header. An agent on an Agent runtime token needs a new "
            "token with a new budget scope, because the token fixes the scope. Or an "
            "Owner or Admin can resume this run in AI Gateway > Runs, in Connectors & "
            "MCP > Analytics & tool calls > Call log, or with POST /agentcc/mcp/runs/"
            "<run scope>/resume/. Resuming reopens the run with a fresh tool-call "
            "allowance; it doesn't clear the run's model or tool budgets."
        ],
        "MANAGED_BUDGET_STATE_UNAVAILABLE": [
            "The budget state could not be checked. Ask an administrator to check "
            "activation and budget policy if the problem continues."
        ],
        "MANAGED_SPEND_PAUSED": [
            "Managed spending is paused. Ask an administrator to raise the exhausted budget or "
            "resume your organization, or use your own provider key."
        ],
        "MANAGED_KEY_PAYMENT_REQUIRED": [
            "This managed API key needs more prepaid credit. Top up its balance before "
            "sending another request."
        ],
        "MANAGED_BUDGET_THROTTLED": [
            "The budget throttle has no available slot. Ask an administrator to check its "
            "window or limit."
        ],
        "MANAGED_KEY_LIST_UNAVAILABLE": [
            "The gateway has not loaded its API key list. Contact your operator if "
            "synchronization does not complete."
        ],
        "MANAGED_MODEL_NOT_PERMITTED": [
            "This model is not permitted for this request. Choose an allowed model with "
            "supported pricing or ask an administrator to adjust the policy."
        ],
        "MANAGED_ROUTER_UNBOUNDED": [
            "This router has no enforceable managed cost bound. Choose a bounded priced "
            "model or use your own provider key."
        ],
        "MANAGED_UNSUPPORTED_FIELD": [
            "This request contains a field that managed models do not support. Remove or "
            "change the indicated field, or use your own provider key."
        ],
        "MANAGED_UNSUPPORTED_ROUTING_FIELD": [
            "This routing field is not supported. Remove it or choose a supported "
            "endpoint or own-provider-key route."
        ],
        "MANAGED_KEY_SCOPE_DENIED": [
            "This key does not allow the requested operation. Use an authorized key or ask "
            "an administrator for an appropriately scoped key."
        ],
        "MANAGED_AGENT_KEY_BUDGET": [
            "The workspace agent-key budget has been reached. Ask an administrator to "
            "raise or repair it, or wait for its stated reset."
        ],
        "MANAGED_TOKEN_LIMIT": [
            "The token throughput limit has been reached. Check its window or ask an "
            "administrator to adjust the authorized limit."
        ],
        "MANAGED_USAGE_PAUSED": [
            "Usage is paused by a budget. Adjust the exhausted budget or contact support; "
            "sending the same request again will not fix it."
        ],
        "MANAGED_QUOTA_EXCEEDED": [
            "The request quota has been reached. Upgrade the plan or obtain more quota "
            "before sending another request."
        ],
        "MANAGED_USAGE_UNAVAILABLE": [
            "Usage cannot be observed for this request. Remove background mode so the "
            "gateway can meter it."
        ],
        "MANAGED_PROVIDER_BUSY": [
            "The provider has no available slot. Check the supplied wait before making "
            "another request."
        ],
        "MANAGED_IDEMPOTENCY_IN_PROGRESS": [
            "A request with this idempotency key is already in progress. Keep the "
            "same request and key when checking it again."
        ],
        "MANAGED_IDEMPOTENCY_OUTCOME_UNKNOWN": [
            "This call may have been charged; its outcome is being checked"
        ],
        "MANAGED_IDEMPOTENCY_KEY_REUSED": [
            "This idempotency key belongs to a different request. Use a new key only "
            "for a genuinely different request body."
        ],
        "MANAGED_MODELS_DISABLED": [
            "Managed models are not configured for this operation. Ask your operator to "
            "configure managed providers."
        ],
        "MANAGED_DEFERRED_UNAVAILABLE": [
            "This organization-key request cannot run in the background. Send it "
            "synchronously."
        ],
        "MANAGED_MODEL_NOT_FOUND": [
            "This model was not found. Check the model catalog and choose a model this key "
            "can call."
        ],
        "MANAGED_GATEWAY_TIMEOUT": [
            "The gateway timed out. Check the request outcome before trying again; do not "
            "automatically replay this request."
        ],
        "MANAGED_MODEL_EXPIRED": [
            "This model has expired or shut down. Choose an active replacement model."
        ],
        "MANAGED_NO_PROVIDER_MATCHES": [
            "No eligible provider matches this request. Adjust provider filters, order, "
            "or fallback settings without bypassing organization policy."
        ],
        "MANAGED_PROVIDER_PREFERENCE_UNAVAILABLE": [
            "This model cannot honor the requested provider preference. "
            "Remove or change it, or choose a model with suitable endpoint "
            "information."
        ],
        "MANAGED_MODEL_AMBIGUOUS": [
            "This model name is ambiguous. Choose a complete model ID from the catalog "
            "instead of a bare name."
        ],
        "MANAGED_NO_AUTO_CANDIDATE": [
            "No eligible automatic model candidate was found. Choose an explicit model or "
            "correct the candidate, capability, and price constraints."
        ],
        "MANAGED_DEFAULT_UNROUTABLE": [
            "The default model has no usable route. Configure a routable default, turn "
            "on credits through the authorized control, or add your own provider."
        ],
        "MANAGED_ROUTE_HINT_UNSUPPORTED": [
            "This route hint is not supported. For model auto, use cost, balanced, "
            "or quality, or omit the hint."
        ],
        "MANAGED_ROUTING_FIELD_UNSUPPORTED": [
            "This routing field is not implemented. Remove it or use a supported "
            "routing field."
        ],
        "MANAGED_INVALID_PROVIDER_PREFERENCE": [
            "This provider preference is invalid. Correct or remove the "
            "indicated field using its documented type and allowed values."
        ],
        "MANAGED_INVALID_ROUTING_FIELD": [
            "This routing field is invalid. Correct or remove it; do not send models "
            "and fallbacks together, and keep model lists within their documented "
            "limits."
        ],
        "MANAGED_EXTRA_BODY_CONFLICT": [
            "An extra_body field conflicts with the request. Remove the duplicate or "
            "make it agree with the top-level field; put model and messages at the top "
            "level."
        ],
        "MANAGED_INVALID_EXTRA_BODY": [
            "extra_body must be a non-nested JSON object with valid request field types. "
            "Correct it or remove it."
        ],
        "MANAGED_PROVIDER_NOT_FOUND": [
            "The selected provider was not found. Correct or remove the provider lock, "
            "or ask an operator to configure it without bypassing access policy."
        ],
        "MANAGED_REFUSAL_UNKNOWN": [
            "The managed request could not be completed. Check its outcome before trying "
            "again; do not automatically replay it."
        ],
        "MANAGED_CREDITS_INSUFFICIENT_AMOUNTS": [
            "Not enough Future AGI credits for this request: it needs "
            "${required} and ${available} is available. Add credits on the "
            "Billing page, lower max_tokens for a smaller request, or use your "
            "own provider key."
        ],
    }
)
err_dict.update(MANAGED_REFUSAL_ERROR_CODES)


def positive_retry_after(value):
    """Finite positive delta seconds, never rounded down or synthesized."""
    if isinstance(value, bool) or value is None:
        return None
    text = str(value).strip()
    if len(text) > 32 or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", text):
        return None
    try:
        seconds = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    if not seconds.is_finite() or seconds <= 0:
        return None
    return int(seconds) if seconds == seconds.to_integral_value() else float(seconds)


def _with_held_credit_reason(status, code, body, wait, headers):
    """The gateway's internal listener removes a refusal's metadata. For this
    code it sends a wait only when other running calls hold the credit."""
    if (
        (status, code) == (402, _MANAGED_CREDITS_INSUFFICIENT)
        and "metadata" not in body
        and wait is not None
        and headers.get("x-agentcc-dispatched") == "false"
    ):
        reason = {"limit_source": "agentcc_in_flight", "remedy_hint": "retry"}
        return {**body, "metadata": reason}
    return body


def managed_refusal_parts(item):
    """Read one SDK envelope; never take its code from attributes or prose."""
    response = getattr(item, "response", None)
    status = getattr(item, "status_code", None)
    if not isinstance(status, int) or isinstance(status, bool):
        status = getattr(response, "status_code", None)
    if isinstance(item, dict):
        status = item.get("status", item.get("status_code"))
    if not isinstance(status, int) or isinstance(status, bool):
        status = None
    body = item if isinstance(item, dict) else getattr(item, "body", None)
    if isinstance(body, dict):
        inner = body.get("error") if isinstance(body.get("error"), dict) else body
    else:
        inner = {}
    code = inner.get("code")
    code = code if isinstance(code, str) else None
    wait = None
    headers = getattr(response, "headers", None)
    try:
        values = [
            value
            for key, value in headers.items()
            if isinstance(key, str) and key.lower() == "retry-after"
        ]
        if len(values) == 1:
            wait = positive_retry_after(values[0])
    except (AttributeError, TypeError, ValueError):
        pass
    inner = _with_held_credit_reason(status, code, inner, wait, headers)
    return status, code, inner, wait


def managed_refusal_metadata(code, body):
    """Per-code display fields only; no request ID, dispatch flag or prose."""
    from datetime import datetime

    meta = body.get("metadata") if isinstance(body, dict) else None
    meta = meta if isinstance(meta, dict) else {}
    checked = {}
    for name, (kind, options) in MANAGED_REFUSAL_METADATA.get(code, {}).items():
        value = meta.get(name)
        if value is None:
            continue
        if kind == "amount":
            amount = _managed_usd(value) if not isinstance(value, bool) else None
            if amount is not None and Decimal(amount) >= 0:
                checked[name] = amount
        elif kind == "integer":
            if (
                isinstance(value, int)
                and not isinstance(value, bool)
                and 0 <= value <= 2**63 - 1
            ):
                checked[name] = value
        elif kind == "models":
            if (
                isinstance(value, list)
                and len(value) <= options
                and all(
                    isinstance(v, str)
                    and len(v) <= 128
                    and re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?", v)
                    for v in value
                )
            ):
                checked[name] = list(value)
        elif kind == "timestamp":
            if isinstance(value, str) and len(value) <= 40:
                try:
                    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                    if parsed.tzinfo is not None:
                        checked[name] = value
                except ValueError:
                    pass
        elif isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value):
            if kind != "enum" or value in options:
                checked[name] = value
    return checked


def classify_managed_refusal(status, code, body=None, retry_after=None):
    """Display classification, independent of every hold/settle/release decision."""
    if (
        not isinstance(status, int)
        or isinstance(status, bool)
        or not isinstance(code, str)
    ):
        return None
    spec = MANAGED_REFUSAL_CONTRACT.get((status, code))
    if spec is None:
        return None
    body = body if isinstance(body, dict) else {}
    metadata = managed_refusal_metadata(code, body)
    wait = positive_retry_after(retry_after)
    message = get_error_message(spec["message_key"])
    remedy = spec["remedy"]
    variant = None
    retryable = spec["retry"] == "after" and wait is not None
    if spec["retry"] == "same_key":
        retryable = wait is not None and wait <= 1
    elif spec["retry"] == "in_flight":
        retryable = (
            wait is not None
            and metadata.get("limit_source") == "agentcc_in_flight"
            and metadata.get("remedy_hint") == "retry"
        )
        if retryable:
            variant = "in_flight"
            message = "Other requests are holding your Future AGI credits right now."
        # Terminal credit refusals keep the D3 copy even when amounts are
        # present; those amounts remain available in the checked metadata.
    elif spec["retry"] == "window":
        # A reason (even unknown) is not evidence of a filled-window refusal.
        raw_meta = body.get("metadata")
        has_reason = isinstance(raw_meta, dict) and "reason" in raw_meta
        reason = metadata.get("reason")
        retryable = (
            not has_reason
            and wait is not None
            and metadata.get("limit_source") == "agentcc_spend_guard"
            and metadata.get("remedy_hint") == "retry"
        )
        if reason in ("request_exceeds_minute_cap", "request_exceeds_hour_cap"):
            message = "This request exceeds the whole spending window's cap. Lower max_tokens before sending a smaller request."
            remedy = "lower_max_tokens"
        elif reason == "new_org_daily_cap":
            message = "Your new organization's daily spending allowance has been reached. Contact support."
            remedy = "contact_support"
        elif retryable:
            message = "The current spending window is full."
    elif code == "managed_billing_unavailable":
        reason = metadata.get("reason")
        if reason == "account_state_missing":
            message = "Billing account state is being restored. Contact your operator if restoration does not complete."
        elif reason == "redis_unavailable":
            message = "The billing store is temporarily unavailable. Contact your operator if the problem continues."
    if retryable:
        message += f" Wait at least {wait} seconds before trying again."
        if spec["retry"] == "same_key":
            message += " Keep the same request and key."
        else:
            remedy = "retry"
    else:
        wait = None
    param = body.get("param")
    if (
        code not in MANAGED_REFUSAL_PARAM_CODES
        or not isinstance(param, str)
        or len(param) > 160
        or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.\[\]-]*", param)
    ):
        param = None
    error_type = body.get("type")
    if error_type not in spec["types"]:
        error_type = spec["type"]
    return {
        "status": status,
        "code": code,
        "type": error_type,
        "category": spec["category"],
        "message": message,
        "remedy": remedy,
        "metadata": metadata,
        "param": param,
        "retryable": retryable,
        "retry_after": wait,
        "display_wait_seconds": wait,
        "display_classification": variant,
        "contract_valid": True,
    }


def _managed_local_refusal(item):
    """Concrete local types establish origin; an SDK attribute does not.

    A local instance implies its defining module is already loaded. Looking
    up those classes avoids importing the routing/ledger layer from this
    shared utility (including while that layer is importing this module).
    """
    import sys

    for module_name, class_name in (
        ("model_hub.services.credit_ledger_port", "ManagedCallRefusal"),
        ("model_hub.services.model_route", "ModelRouteError"),
    ):
        cls = getattr(sys.modules.get(module_name), class_name, None)
        if isinstance(cls, type) and isinstance(item, cls):
            return True
    return False


def _managed_gateway_refusal(item):
    """Gateway carriers must validate even an unknown or absent code.

    A plain ManagedRouteDenied is a DSX-local denial, not this carrier.
    Use an already-loaded concrete class rather than spoofable attributes.
    """
    import sys

    cls = getattr(
        sys.modules.get("model_hub.services.model_route"), "ManagedRouteRefused", None
    )
    return isinstance(cls, type) and isinstance(item, cls)


def _managed_display_source(error):
    """The first local refusal or SDK envelope is authoritative, even invalid.

    Only non-SDK wrappers may be unwrapped. In particular a BYOK/unknown
    outer response must never inherit a credit verdict from a nested cause.
    """
    for item in _managed_error_chain(error):
        if (
            _managed_local_refusal(item)
            or isinstance(item, dict)
            or hasattr(item, "body")
            or hasattr(item, "status_code")
            or hasattr(item, "response")
        ):
            return item
    return None


def _generic_managed_display(status=None):
    """A non-contract code cannot acquire a credit/rate/permission banner."""
    if (
        not isinstance(status, int)
        or isinstance(status, bool)
        or not 100 <= status <= 599
    ):
        status = 502
    return {
        "status": status,
        "code": "MANAGED_ROUTE_CALL_FAILED",
        "type": "server_error",
        "category": "generic",
        "message": MANAGED_REFUSAL_ERROR_CODES["MANAGED_REFUSAL_UNKNOWN"][0],
        "remedy": "check_outcome",
        "metadata": {},
        "param": None,
        "retryable": False,
        "retry_after": None,
        "display_wait_seconds": None,
        "display_classification": None,
        "contract_valid": False,
    }


def managed_gateway_display(error):
    """Checked presentation data, never a money/refusal/retry decision.

    Call only at a known managed boundary. A concrete local error may carry
    a projection made at SDK normalization; SDK lookalike attributes do not
    establish that origin. Local DSX denials without a gateway tuple return
    None so their own copy/status survives. This helper must not replace an
    already-selected terminal outcome even if an envelope cannot be read.
    """
    try:
        item = _managed_display_source(error)
        if _managed_local_refusal(item):
            stored = getattr(item, "gateway_display", None)
            if isinstance(stored, dict):
                # Revalidate even our stored projection; never trust stored copy.
                body = {
                    "metadata": stored.get("metadata"),
                    "type": stored.get("type"),
                    "param": stored.get("param"),
                }
                return classify_managed_refusal(
                    stored.get("status"),
                    stored.get("code"),
                    body,
                    stored.get("display_wait_seconds"),
                ) or _generic_managed_display(stored.get("status"))
            code = getattr(item, "code", None)
            if code not in _MANAGED_CODES:
                if _managed_gateway_refusal(item) or (
                    code == "MANAGED_ROUTE_CALL_FAILED"
                    and getattr(item, "contract_valid", None) is False
                ):
                    return _generic_managed_display(getattr(item, "http_status", None))
                return None
            # A class's default retry_after is NOT an HTTP Retry-After header.
            # The compatibility marker belongs only to concrete normalized
            # local types; still require the canonical status/code pair.
            wait = (
                getattr(item, "display_wait_seconds", None)
                if getattr(item, "contract_valid", False) is True
                else None
            )
            status = getattr(item, "http_status", None)
            body = {
                "metadata": getattr(item, "metadata", getattr(item, "details", {})),
                "type": getattr(item, "error_type", None),
                "param": getattr(item, "param", None),
            }
            return classify_managed_refusal(
                status, code, body, wait
            ) or _generic_managed_display(status)
        status, code, body, wait = managed_refusal_parts(item)
        return classify_managed_refusal(
            status, code, body, wait
        ) or _generic_managed_display(status)
    except Exception:  # noqa: BLE001 - enrichment is optional; the generic managed message is kept
        # Enrichment is optional. A broken descriptor/parser cannot escape in
        # place of the ValueError the frozen ledger already selected.
        return _generic_managed_display()


def _managed_checked_display(item, *, managed_context=False):
    """Project a concrete local refusal or an explicitly managed SDK envelope."""
    if _managed_local_refusal(item):
        code = getattr(item, "code", None)
        # Settlement outcomes stay primary; their gateway cause is separate
        # original_refusal data, never an automatic replay or a usage banner.
        if code not in {
            "MANAGED_OUTCOME_PENDING_RECONCILE",
            "CREDIT_SETTLEMENT_FAILED",
            "MANAGED_CALL_ALREADY_COMPLETED",
        }:
            display = managed_gateway_display(item)
            if display is not None:
                return display
        return {
            "code": code,
            "message": item.message,
            "display_classification": getattr(item, "display_classification", None),
        }
    if not managed_context or item is None:
        return None
    return managed_gateway_display(item)


def _managed_invalid_sdk(error, *, managed_context=False):
    if not managed_context:
        return False
    item = _managed_display_source(error)
    if item is None:
        return False  # Local validation/timeouts still use the existing rules.
    return _managed_checked_display(item, managed_context=True) is None


_MANAGED_CREDITS_INSUFFICIENT = "managed_credits_insufficient"
_MANAGED_MESSAGE_KEYS = {
    code: spec["message_key"] for (_, code), spec in MANAGED_REFUSAL_CONTRACT.items()
}
_MANAGED_CODES = frozenset(_MANAGED_MESSAGE_KEYS) | {_MANAGED_CREDITS_INSUFFICIENT}
# A managed refusal raised after its call was sent and charged carries
# ``dispatched = True`` (credit_ledger_port and model_route set it); its copy
# must disclose the charge for every refusal, including already-terminal ones.
_MANAGED_AFTER_DISPATCH_KEYS = {
    "managed_billing_unavailable": "MANAGED_BILLING_UNAVAILABLE_AFTER_DISPATCH",
    "managed_credits_exhausted": "MANAGED_REFUSED_AFTER_DISPATCH",
    "managed_credits_insufficient": "MANAGED_REFUSED_AFTER_DISPATCH",
    "INSUFFICIENT_CREDIT": "MANAGED_REFUSED_AFTER_DISPATCH",
    "agent_budget_exhausted": "MANAGED_REFUSED_AFTER_DISPATCH",
    "budget_exceeded": "MANAGED_REFUSED_AFTER_DISPATCH",
    "org_budget_exceeded": "MANAGED_REFUSED_AFTER_DISPATCH",
    "permission_denied": "MANAGED_REFUSED_AFTER_DISPATCH",
    "managed_spend_velocity": "MANAGED_REFUSED_AFTER_DISPATCH",
    "rate_limit_exceeded": "MANAGED_REFUSED_AFTER_DISPATCH",
    "MANAGED_CREDITS_REFUSED": "MANAGED_REFUSED_AFTER_DISPATCH",
    "MANAGED_ROUTE_LIMITED": "MANAGED_REFUSED_AFTER_DISPATCH",
    "MANAGED_ROUTE_DENIED": "MANAGED_REFUSED_AFTER_DISPATCH",
    "MANAGED_CALL_FAILED_AFTER_DISPATCH": "MANAGED_FAILED_AFTER_DISPATCH",
    "MANAGED_ROUTE_CALL_FAILED": "MANAGED_FAILED_AFTER_DISPATCH",
    "MANAGED_ROUTE_TIMEOUT": "MANAGED_FAILED_AFTER_DISPATCH",
}
# permission_denied is also an ordinary provider code; it is a managed refusal
# only on a typed DSX refusal (credit_ledger_port.ManagedPermissionDeniedError).
_TYPED_ONLY_CODES = {"permission_denied": "MANAGED_PERMISSION_DENIED"}
# error.code as a JSON / dict field, as code=<value>, or as a leading "<code>:".
_MANAGED_CODE_FIELD = re.compile(r"""['"]code['"]\s*[:=]\s*['"]([a-z_]+)['"]""")
_MANAGED_CODE_ASSIGN = re.compile(r"""\bcode=['"]?([a-z_]+)""")
_MANAGED_CODE_PREFIX = re.compile(r"""^\s*([a-z_]+)\s*:""")
_MANAGED_META_FIELDS = {
    key: re.compile(r"""['"]%s['"]\s*:\s*['"]?([A-Za-z0-9_.]+)""" % key)  # noqa: UP031  # kept as is; an f-string would build the same pattern
    for key in ("limit_source", "remedy_hint", "required_usd", "available_usd")
}


def _managed_error_chain(error):
    seen = set()
    item = error
    while item is not None and id(item) not in seen:
        seen.add(id(item))
        yield item
        if not isinstance(item, BaseException):
            return
        item = item.__cause__ or item.__context__


def _managed_safe_text(item):
    if isinstance(item, str):
        return item
    try:
        return str(item)
    except Exception:  # noqa: BLE001 - display text is best effort; an unprintable item renders as empty
        return ""


def _managed_text_code(text):
    # Compatibility symbol only: prose is never a structured managed code.
    return None


def _managed_metadata_from_text(text):
    return {}


def _managed_fields(item, *, managed_context=False):
    found = _managed_checked_display(item, managed_context=managed_context)
    if found is None:
        return None
    return found["code"], {
        "_safe_message": found["message"],
        "_display_classification": found.get("display_classification"),
    }


def _managed_refusal(error, *, managed_context=False):
    """Classify exactly one boundary; invalid outer envelopes stop the search."""
    return _managed_fields(
        _managed_display_source(error), managed_context=managed_context
    )


def _managed_unknown_outcome(error):
    keys = {
        "MANAGED_CALL_ALREADY_COMPLETED": "MANAGED_CALL_ALREADY_COMPLETED",
        "MANAGED_OUTCOME_PENDING_RECONCILE": "MANAGED_OUTCOME_PENDING_RECONCILE",
        "CREDIT_SETTLEMENT_FAILED": "MANAGED_SETTLEMENT_UNKNOWN",
    }
    item = _managed_display_source(error)
    if _managed_local_refusal(item):
        key = keys.get(getattr(item, "code", None))
        if key:
            return get_error_message(key)
    return None


def _managed_after_dispatch(error):
    """Charged copy only from the first concrete local refusal boundary."""
    item = _managed_display_source(error)
    if (
        not _managed_local_refusal(item)
        or getattr(item, "dispatched", False) is not True
    ):
        return None
    code = getattr(item, "code", None)
    if isinstance(code, str) and code in _MANAGED_AFTER_DISPATCH_KEYS:
        return get_error_message(_MANAGED_AFTER_DISPATCH_KEYS[code])
    return get_error_message("MANAGED_FAILED_AFTER_DISPATCH")


def _managed_usd(value):
    """A bounded amount as text, or None. The exponent is checked before any
    context-sensitive arithmetic (abs() of 1E1000000 raises decimal.Overflow
    under the default context); adjusted() and copy_abs() never round."""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ArithmeticError, ValueError, TypeError):
        return None
    if not amount.is_finite():
        return None
    if amount and not -12 <= amount.adjusted() <= 12:
        return None
    if amount.copy_abs() >= Decimal("1e9"):
        return None
    try:
        return format(amount.quantize(Decimal("0.000001")).normalize(), "f")
    except ArithmeticError:
        return None


def _managed_in_flight_retry(metadata):
    return (
        metadata.get("limit_source") == "agentcc_in_flight"
        and metadata.get("remedy_hint") == "retry"
    )


def _managed_in_flight_display(metadata):
    # Display classification survives terminalization; it never authorizes retry.
    return metadata.get(
        "_display_classification"
    ) == "in_flight" or _managed_in_flight_retry(metadata)


def _managed_message(found):
    code, metadata = found
    return metadata.get("_safe_message") or get_error_message(
        _MANAGED_MESSAGE_KEYS[code]
    )


def _managed_usage_code(found):
    code, metadata = found
    if code not in _MANAGED_CODES:
        return None  # local-only/generic outcomes never acquire a usage banner
    if code == _MANAGED_CREDITS_INSUFFICIENT and _managed_in_flight_display(metadata):
        return None  # transient: retried, no usage banner
    return code


def get_specific_error_message(error, is_llm_error=None, *, managed_context=False):
    """
    Maps specific error types, statuses, or messages to the appropriate error code.
    Returns the appropriate error message from err_dict.

    Parameters:
    - error: The error object, status string, or error message to analyze
    - managed_context: trusted caller opt-in for a raw managed SDK failure;
      never infer this from its status, code, message, or provider name.

    Returns:
    - A user-friendly error message string
    """
    # One key: a managed refusal code has its own message, before every other
    # rule (including the LLM passthrough): never raw gateway text. A refusal
    # raised after its call was sent and charged never says "not run".
    unknown = _managed_unknown_outcome(error)
    if unknown is not None:
        return unknown
    after_dispatch = _managed_after_dispatch(error)
    if after_dispatch is not None:
        return after_dispatch
    managed = _managed_refusal(error, managed_context=managed_context)
    if managed is not None:
        return _managed_message(managed)

    if _managed_invalid_sdk(error, managed_context=managed_context):
        return get_error_message("MANAGED_REFUSAL_UNKNOWN")

    from tfc.ee_gates import jev_error_message

    # A failed Jev run gets its own fixed text: its codes (JEV_RATE_LIMITED,
    # say) would otherwise match the generic checks below.
    jev_message = jev_error_message(error)
    if jev_message is not None:
        return jev_message

    error_message = str(error)
    error_message_lower = error_message.lower()
    error_status = None

    # Check if its litellm Error
    if is_llm_error:
        return error_message

    # Check if it's a ValueError with a tuple structure
    if (
        isinstance(error, ValueError)
        and isinstance(error.args, tuple)
        and len(error.args) > 1
    ):
        error_status = str(error.args[1])

    # Check for rate limit errors.
    # NOTE: Avoid matching generic "rate" tokens from normal validation errors.
    if error_status and (
        "rate_limited" in error_status
        or "rate limit" in error_status.lower()
        or "too many requests" in error_status.lower()
        or "429" in error_status
    ):
        return get_error_message("RATE_LIMIT_REACHED")

    # For plain ValueError messages, prefer returning user-facing validation text
    # rather than coercing to RATE_LIMIT_REACHED via broad keyword matching.
    if isinstance(error, ValueError) and not error_status:
        pass
    elif (
        "rate_limited" in error_message_lower
        or "rate limit" in error_message_lower
        or "too many requests" in error_message_lower
        or "429" in error_message
    ):
        return get_error_message("RATE_LIMIT_REACHED")

    # Preserve legacy matches and recognize this module's own copy on re-normalization.
    if error_status and (
        "insufficient_credits" in error_status or "Credits" in error_status
    ):
        return get_error_message("INSUFFICIENT_CREDITS")
    if (
        "insufficient_credits" in error_message
        or "insufficient" in error_message.lower()
        or "Insufficient Credits" in error_message
        or get_error_message("INSUFFICIENT_CREDITS").lower() in error_message_lower
    ):
        return get_error_message("INSUFFICIENT_CREDITS")

    # Check for specific known error patterns
    if error_message in [
        "Invalid context format",
        "Unable to generate",
        "All values in",
        "Invalid format",
    ]:
        return error_message

    # If it's a ValueError with a tuple structure but not one of the specific cases above
    if (
        isinstance(error, ValueError)
        and isinstance(error.args, tuple)
        and len(error.args) > 1
    ):
        return f"{error.args[0]} {error.args[1]}"

    # If it contains "API call not allowed" text
    if "API call not allowed" in error_message:
        return error_message

    # Default case - return the original error message if it's a ValueError
    if isinstance(error, ValueError):
        if error_message in err_dict:
            return get_error_message(error_message)
        return error_message

    # For any other exception, use the generic error message
    return get_error_message("FAILED_TO_PROCESS_EVALUATION")


def get_usage_error_code(error, *, managed_context=False):
    """Return a billing/usage error_code for rate-limit or credit-exhaustion
    errors, else None.

    Mirrors the detection in get_specific_error_message so the per-cell eval
    error path can stamp value_infos with a code the frontend upgrade banner
    recognises (see ErrorCellRenderer USAGE_LIMIT_CTA). Returns codes from the
    same taxonomy as the usage pre-check (CheckResult.error_code).
    """
    if _managed_unknown_outcome(error) is not None:
        return None
    managed = _managed_refusal(error, managed_context=managed_context)
    if managed is not None:
        # One key: the contract's error.code itself (never FREE_TIER_LIMIT,
        # never RATE_LIMITED for a budget); None for the in-flight retry.
        return _managed_usage_code(managed)
    if _managed_invalid_sdk(error, managed_context=managed_context):
        return None

    from tfc.ee_gates import describe_jev_error

    # TypeSafe's rate limit is the org's own, not a Future AGI plan limit.
    if describe_jev_error(error) is not None:
        return None
    error_message = str(error)
    error_status = ""
    if (
        isinstance(error, ValueError)
        and isinstance(error.args, tuple)
        and len(error.args) > 1
    ):
        error_status = str(error.args[1])
    haystack = f"{error_message} {error_status}".lower()
    if (
        "rate_limited" in haystack
        or "rate limit" in haystack
        or "too many requests" in haystack
        or "429" in haystack
    ):
        return "RATE_LIMITED"
    if (
        "insufficient_credits" in haystack
        or "insufficient credits" in haystack
        or get_error_message("INSUFFICIENT_CREDITS").lower() in haystack
    ):
        return "FREE_TIER_LIMIT"
    return None


def get_error_for_api_status(status):
    """
    Maps API call status codes to appropriate error messages.
    This function can be used to directly get an error message for a status code.

    Parameters:
    - status: The API call status code

    Returns:
    - A user-friendly error message string
    """
    # This API accepts a local code enum, not SDK exception prose.
    if isinstance(status, str) and status in _MANAGED_MESSAGE_KEYS:
        return get_error_message(_MANAGED_MESSAGE_KEYS[status])
    managed = _managed_refusal(status)
    if managed is not None:
        return _managed_message(managed)
    status_str = str(status).lower()

    # Map common API statuses to error codes
    if "rate_limited" in status_str:
        return get_error_message("RATE_LIMIT_REACHED")
    elif "insufficient_credits" in status_str:
        return get_error_message("INSUFFICIENT_CREDITS")
    else:
        return f"API call not allowed: {status}"


class UsageLimitDeclined(ValueError):
    """The usage limiter declined a call before it was made.

    Raised only for the ``rate_limited`` API call status: nothing was sent to a
    model provider and nothing was charged. The message is the plan text users
    see, and ``error_code`` is the per-cell usage code the upgrade banner reads
    (see get_usage_error_code). Every other status keeps
    get_error_for_api_status.
    """

    error_code = "RATE_LIMITED"

    def __init__(self, status):
        super().__init__(get_error_message("RATE_LIMIT_REACHED"))
        self.status = str(status)


# ── Billing & Entitlement Error Codes (Phase 4.7) ──────────────────────────
# These codes are returned by billing/entitlement checks in API responses.
# Each entry: code → [message]. HTTP status is set by the view, not here.
#
# Code                    | HTTP | Trigger
# FREE_TIER_LIMIT         | 403  | Free plan allowance exhausted
# RATE_LIMITED             | 429  | API rate limit exceeded
# ENTITLEMENT_LIMIT       | 403  | Resource count limit reached (monitors, KBs, etc.)
# ENTITLEMENT_DENIED      | 403  | Boolean feature not on current plan
# BUDGET_PAUSED           | 403  | User's own budget paused this dimension
# PAYMENT_REQUIRED        | 402  | No payment method on file
# ACCOUNT_SUSPENDED       | 403  | Payment failed, account in dunning
# LICENSE_EXPIRED         | 403  | EE license expired
# LICENSE_FEATURE_DENIED  | 403  | EE license lacks this feature
BILLING_ERROR_CODES = {
    "FREE_TIER_LIMIT": [
        "Free tier allowance exhausted. Upgrade to Pay-as-you-go to continue."
    ],
    "RATE_LIMITED": ["Too many requests. Please wait and retry."],
    "ENTITLEMENT_LIMIT": [
        "Resource limit reached for your current plan. Upgrade to increase limits."
    ],
    "ENTITLEMENT_DENIED": ["This feature is not available on your current plan."],
    "BUDGET_PAUSED": [
        "Usage paused by your budget rule. Raise or remove the budget to continue."
    ],
    "PAYMENT_REQUIRED": [
        "A payment method is required. Please add a card to continue."
    ],
    "ACCOUNT_SUSPENDED": [
        "Your account has an outstanding payment issue. Please update your payment method."
    ],
    "LICENSE_EXPIRED": [
        "Your Enterprise Edition license has expired. Please renew to continue using EE features."
    ],
    "LICENSE_FEATURE_DENIED": [
        "This feature is not included in your current license band. Upgrade to access it."
    ],
}

# Merge billing error codes into the main dict
err_dict.update(BILLING_ERROR_CODES)

# ── Login Error Codes ────────────────────────────────────────────────────
LOGIN_ERROR_CODES = {
    "LOGIN_IP_BLOCKED": [
        "Your IP address has been temporarily blocked due to multiple failed attempts. Please try again later."
    ],
    "LOGIN_IP_RATE_LIMITED": [
        "Too many login attempts from your network. Please try again later."
    ],
    "LOGIN_ACCOUNT_BLOCKED": [
        "Account temporarily blocked due to too many failed attempts. Please try again later."
    ],
    "LOGIN_RECAPTCHA_FAILED": ["reCAPTCHA verification failed. Please try again."],
    "LOGIN_INVALID_CREDENTIALS": [
        "Invalid email or password. Please check your credentials and try again."
    ],
    "LOGIN_ACCOUNT_DEACTIVATED": [
        "Your account has been deactivated. Please contact your organization admin."
    ],
    "LOGIN_TOO_MANY_ATTEMPTS": [
        "Too many failed login attempts. Your account has been temporarily blocked."
    ],
    "LOGIN_UNEXPECTED_ERROR": [
        "An unexpected error occurred during login. Please try again."
    ],
    "LOGIN_SERVICE_UNAVAILABLE": [
        "Sign-in is temporarily unavailable. Please try again in a moment."
    ],
    "LOGIN_PASSWORD_RESET_RATE_LIMITED": [
        "Too many password reset requests. Please try again later."
    ],
    "WEBHOOK_URL_NOT_HTTPS": ["Webhook URLs must use HTTPS."],
    "WEBHOOK_URL_INVALID": [
        "Use a host name or a standard IP address, with no user name, password or fragment."
    ],
    "WEBHOOK_URL_UNSAFE_ADDRESS": [
        "This URL points to a private, local or internal address. Private, local and cloud metadata addresses are blocked."
    ],
    "WEBHOOK_HOST_NOT_ALLOWED": ["This host is not in the allowed hosts for webhooks."],
    "WEBHOOK_HEADER_RESERVED": [
        "This header name is reserved: Future AGI sets it on every request."
    ],
    "WEBHOOK_HEADER_INVALID": [
        "Headers need RFC 7230 token names and values without control characters: at most 20, 4 KB in total."
    ],
    "WEBHOOK_SECRET_INVALID": [
        "A signing secret is whsec_ followed by the base64 of 24 to 64 bytes."
    ],
    "WEBHOOK_EVENT_TYPE_UNKNOWN": [
        "This event type is not in the webhooks event catalog."
    ],
    "WEBHOOK_FILTER_INVALID": ["This filter is not valid for the event type."],
    "WEBHOOK_ENDPOINT_LIMIT": ["You have reached the limit of webhooks here."],
    "WEBHOOK_ENDPOINT_DISABLED": ["Turn this webhook on first."],
    "WEBHOOK_BODY_EXPIRED": [
        "This delivery is older than 30 days, so its body is no longer kept."
    ],
    "WEBHOOK_PAYLOAD_FULL_NOT_ALLOWED": [
        "Your organization doesn't allow prompt text in webhooks. An org admin can change this."
    ],
    "WEBHOOK_RATE_LIMITED": [
        "Too many webhook changes in a short time. Wait a moment and try again."
    ],
    "WEBHOOK_TEST_RATE_LIMITED": ["Wait a moment before sending another test."],
    "WEBHOOK_LISTEN_EXPIRED": ["This listen session has expired."],
    "WEBHOOK_KIND_UNAVAILABLE": ["Only HTTPS endpoints can be created here."],
    "WEBHOOK_SENDING_OFF": ["Sending is off on this install, so a test can't be sent."],
    "WEBHOOK_KEYS_MISSING": [
        "Webhooks can't store URLs or secrets on this install yet: WEBHOOKS_ENCRYPTION_KEYS is not set."
    ],
    "WEBHOOK_DELIVERY_IN_FLIGHT": [
        "This delivery is being sent right now. Try again in a moment."
    ],
    "WEBHOOK_DELIVERY_NOT_REDELIVERABLE": [
        "A cancelled delivery can't be redelivered."
    ],
    "WEBHOOK_BULK_TOO_LARGE": [
        "A bulk redelivery takes at most 1,000 deliveries. Narrow the filter."
    ],
    "WEBHOOK_NAME_TAKEN": ["A webhook with this name already exists here."],
    "WEBHOOK_POLICY_INVALID": [
        "A workspace can narrow the organization's allowed hosts, never widen them."
    ],
    "WEBHOOK_NOT_FOUND": ["Not found."],
    "WEBHOOK_FORBIDDEN": ["You don't have permission to do this with webhooks."],
}

err_dict.update(LOGIN_ERROR_CODES)

# Controlled rollout of the hosted Omega products (READINESS 3.13, L07). The codes are the same on
# every wall (Django views, the Hub, the gateway, EE), so they stay lower-case like the gateway's.
OMEGA_ROLLOUT_ERROR_CODES = {
    "product_not_admitted": ["Not found.", ""],
    "product_paused": [
        "This product is paused.",
        "Try again later.",
    ],
    "verification_unavailable": [
        "Access could not be verified just now.",
        "Try again in a few seconds.",
    ],
}

err_dict.update(OMEGA_ROLLOUT_ERROR_CODES)

# A Console agent's learning curves (learning-service P1-09, tracer/views/omega_agent_curves.py).
OMEGA_AGENT_CURVES_ERROR_CODES = {
    "OMEGA_AGENT_CURVES_INVALID_ID": [
        "This agent id is not valid. Open the agent from the Console."
    ],
    "OMEGA_AGENT_CURVES_WORKSPACE_REQUIRED": [
        "Choose a workspace before opening this agent's curves."
    ],
    "OMEGA_AGENT_CURVES_PROJECT_NOT_FOUND": [
        "This agent's Observe project was not found in your workspace."
    ],
    "OMEGA_AGENT_CURVES_INVALID_WINDOW": [
        "Choose a window of 1 to {} days that ends no later than today (UTC), with the "
        "start date on or before the end date."
    ],
    "OMEGA_AGENT_CURVES_TOO_MANY_RUNS": [
        "This agent has more than {} runs in the chosen window. Choose a shorter window."
    ],
    "OMEGA_AGENT_CURVES_FAILED": [
        "This agent's curves could not be read just now. Try again in a minute."
    ],
}

err_dict.update(OMEGA_AGENT_CURVES_ERROR_CODES)

# The Observe link of an Omega deployment (SPEC 5.3, tracer/views/omega_deployments.py).
OMEGA_DEPLOYMENT_OBSERVE_ERROR_CODES = {
    "OMEGA_DEPLOYMENT_OBSERVE_INVALID_ID": [
        "This deployment id is not valid. Open the deployment from the Deployments tab."
    ],
    "OMEGA_DEPLOYMENT_OBSERVE_INVALID_NAME": [
        "A deployment name starts with a lowercase letter and has at most 40 lowercase "
        "letters, digits and dashes."
    ],
    "OMEGA_DEPLOYMENT_OBSERVE_WORKSPACE_REQUIRED": [
        "Choose a workspace before linking this deployment to Observe."
    ],
    "OMEGA_DEPLOYMENT_OBSERVE_NOT_FOUND": [
        "This deployment was not found in your workspace."
    ],
    "OMEGA_DEPLOYMENT_OBSERVE_NAME_TAKEN": [
        "The project {} already exists in this workspace and is not an Observe project. "
        "Rename or delete it, then open the deployment again."
    ],
    "OMEGA_DEPLOYMENT_OBSERVE_FAILED": [
        "The Observe project for this deployment could not be set up. Try again in a minute."
    ],
    # 200 with the project linked: the two default alerts wait (ensure/quota.py).
    # The plan's monitor limit is used up. Muted monitors count; deleted ones do not.
    "OMEGA_DEPLOYMENT_OBSERVE_ALERTS_AT_LIMIT": [
        "The two default alerts are not set up yet: they need {needed} monitors, and "
        "your plan allows {limit} for your organization with {current} in use. To make "
        "room, delete {to_free} of your monitors in Observe, under Alerts, in any of "
        "your organization's workspaces (a muted monitor still counts), or upgrade your "
        "plan. The alerts are created the next time this deployment's Overview opens."
    ],
    # The plan's number is below the pair's: deleting monitors can never make room.
    "OMEGA_DEPLOYMENT_OBSERVE_ALERTS_PLAN_TOO_SMALL": [
        "The two default alerts are not set up: they need {needed} monitors, and your "
        "plan allows {limit} in all. Upgrade your plan to add them; they are created "
        "the next time this deployment's Overview opens."
    ],
    # The plan answered: monitors are not part of it (or not configured for it).
    "OMEGA_DEPLOYMENT_OBSERVE_ALERTS_NOT_ON_PLAN": [
        "The two default alerts are not set up: your plan does not include alert "
        "monitors. Upgrade your plan to add them; they are created the next time this "
        "deployment's Overview opens."
    ],
    # The entitlement service did not answer; nothing for the user to free.
    "OMEGA_DEPLOYMENT_OBSERVE_ALERTS_PLAN_UNAVAILABLE": [
        "The two default alerts are not set up yet: your plan could not be checked just "
        "now. They are created the next time this deployment's Overview opens."
    ],
}

err_dict.update(OMEGA_DEPLOYMENT_OBSERVE_ERROR_CODES)

# The Observe link of a Console agent (learning-service P1-08, tracer/views/omega_agents.py).
OMEGA_AGENT_OBSERVE_ERROR_CODES = {
    "OMEGA_AGENT_OBSERVE_INVALID_ID": [
        "This agent id is not valid. Open the agent from the Console."
    ],
    "OMEGA_AGENT_OBSERVE_INVALID_NAME": [
        "An agent name has 1 to 200 characters, with no control characters and no "
        "spaces at either end."
    ],
    "OMEGA_AGENT_OBSERVE_WORKSPACE_REQUIRED": [
        "Choose a workspace before linking this agent to Observe."
    ],
    "OMEGA_AGENT_OBSERVE_NOT_FOUND": ["This agent was not found in your workspace."],
    "OMEGA_AGENT_OBSERVE_NAME_TAKEN": [
        "The project {} already exists in this workspace for something else. Rename or "
        "delete it, then open the agent again."
    ],
    "OMEGA_AGENT_OBSERVE_FAILED": [
        "The Observe project for this agent could not be set up. Try again in a minute."
    ],
    # 200 with the project linked: the two default alerts wait (ensure/quota.py).
    "OMEGA_AGENT_OBSERVE_ALERTS_AT_LIMIT": [
        "The two default alerts are not set up yet: they need {needed} monitors, and "
        "your plan allows {limit} for your organization with {current} in use. To make "
        "room, delete {to_free} of your monitors in Observe, under Alerts, in any of "
        "your organization's workspaces (a muted monitor still counts), or upgrade your "
        "plan. The alerts are created the next time this agent's page opens."
    ],
    "OMEGA_AGENT_OBSERVE_ALERTS_PLAN_TOO_SMALL": [
        "The two default alerts are not set up: they need {needed} monitors, and your "
        "plan allows {limit} in all. Upgrade your plan to add them; they are created "
        "the next time this agent's page opens."
    ],
    "OMEGA_AGENT_OBSERVE_ALERTS_NOT_ON_PLAN": [
        "The two default alerts are not set up: your plan does not include alert "
        "monitors. Upgrade your plan to add them; they are created the next time this "
        "agent's page opens."
    ],
    "OMEGA_AGENT_OBSERVE_ALERTS_PLAN_UNAVAILABLE": [
        "The two default alerts are not set up yet: your plan could not be checked just "
        "now. They are created the next time this agent's page opens."
    ],
    # 200 with the project linked: this agent's runs are not analysed (ensure/mistakes.py).
    "OMEGA_AGENT_OBSERVE_MISTAKES_NOT_ON_PLAN": [
        "Mistakes are not analysed for this agent: your plan does not include Error "
        "Feed. Analysis starts the next time this agent's page opens after it is added."
    ],
    "OMEGA_AGENT_OBSERVE_MISTAKES_TURNED_OFF": [
        "Mistakes are not analysed for this agent: analysis is turned off, or set to 0%, "
        "in its Observe project's settings."
    ],
}

err_dict.update(OMEGA_AGENT_OBSERVE_ERROR_CODES)

# get_error_message("METRIC_VALID_CONTENT")

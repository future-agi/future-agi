export const Events = {
  pageView: "Page View",
  apiError: "api_error",
  loginFailed: "login_failed",
  signupSubmitted: "signup_submitted",
  signupFailed: "signup_failed",
  loginStarted: "Login Started",
  loginCompleted: "Login Completed",
  loginStatus: "User Login Status",
  resetPasswordRequest: "Password Reset Requested",
  passwordChangeEvents: "Password Change Events",
  newUserSignUp: "Signup_details_submitted",
  // A sign-up submit that did not go through, with a constant reason only.
  signupSubmitFailed: "Signup_submit_failed",
  // No reCAPTCHA token for an auth request, with a constant reason and action.
  recaptchaTokenFailed: "Recaptcha_token_failed",
  // A refused social sign-in shown on the login page, with reason_code and provider only.
  authDeniedShown: "auth_denied_shown",
  signInPageVisited: "Sign In Page Visited", //
  forgotPassPageVisited: "Forgot Password Initial Page Visited", //
  changePassPageVisitied: "Forgot Password (Change Password Page)", //
  signUpPageVisited: "Sign Up Page Visited", //
  setupOrgPageVisited: "Set Up Org Page Visited", //
  signUpCompleted: "Sign Up completed",

  loginClicked: "Login_clicked",
  forgotPasswordClicked: "Forgot_password_clicked",
  ssoLoginClicked: "SSO_login_clicked",
  sendPasswordClicked: "Send_password_clicked",
  setupOrganizationClicked: "Set_up_organization_clicked",
  demoVideoPageLoaded: "Demo_video_page_loaded",
  ssoSignupClicked: "SSO_signup_clicked",

  createOrganizationSetup: "Create Organization Clicked",

  deletedSavedPrompt: "Prompt_saved_deleted",
  promptMethodClicked: "Prompt_method_clicked",
  promptRenamed: "Prompt_renamed",
  savedPromptSearched: "Prompt_saved_searched ",
  promptManagementPageVisited: " Prompt_management_page_visited", //

  //create a prompt from scratch
  // promptDropdownChanged: "PM Prompt Dropdown Changed",
  // clickedDuplicatePrompt: "PM Duplicate Prompt Clicked",
  // userImageClicked: "PM Upload Image Clicked",
  // userImagedUploaded: "PM Upload Image Status",
  // userAddMessage: "PM Add Message Clicked",
  // modelSettingsClicked: "PM Model Settings Drawer Opened",
  // generatePromptClicked: "PM Generate Prompt Drawer Opened",
  // promptInstructionsChanged: "PM User Prompt Instructions changed",
  // variableDrawerClicked: "PM Variables Drawer Opened",
  // runPromptInitiated: "PM Run Prompt Initiated",
  // modelSettingsApplied: "PM Model Setting Applied",
  // modelSettingsCancelled: "PM Model Setting Cancelled",
  // promptFromScratchVisited: "Writing a Prompt from Scratch Page Visited",

  //generate prompt section
  // samplePromptSelected: "PM Sample Prompt Selected",
  // userPromptEntered: "PM User Prompt Entered",
  // promptEdited: "PM Prompt Edited",
  // GeneratePromptClicked: "PM Generate Prompt button clicked",
  // followUpPromptClicked: "PM Follow up Prompt Submitted",
  // generatedPromptApplied: "PM Generated Prompt Applied",
  // generatedPromptCopied: "PM Generated/Improve Prompt Copied",
  // prevGeneratedPrompt: "PM Previous Generated/Improve Prompt",
  // nextGeneratedPrompt: "PM Next Generated/Improve Prompt",

  //improve prompt section

  //improve prompt section
  // improvePromptClicked: "PM Improve Prompt Clicked",
  // userEnteredPrompt: "PM User Prompt Entered",
  // improvementScopeEntered: "PM Improvement Scope Entered",
  // improvePromptApplied: "PM Improved Prompt Applied",

  //Settings page
  administrationButtonClicked: "Administraction button clicked",
  ProfileButtonlicked: "Profile button clicked",
  apiKeysButtonClicked: "API Keys button clicked",
  managePlansButtonClicked: "Manage Plans button clicked",
  logoutButtonClicked: "Logout button clicked",

  //profile
  editNameClicked: "Edit Full Name",
  updateFullNameClicked: "Update full name clicked ",
  restPassClicked: "Password Reset Link Clicked",
  profilePageVisited: "Profile Page Visited", //

  //API key
  // apiKeyBoxClicked: "API Key Textbox clicked",
  // saveApiClicked: "Save API Key Clicked",
  apiPageVisited: "API_key_page_visited",
  apikeyCopied: "API_key_copied",
  //

  //Plans and pricing
  // yearToggleClicked: "Yearly Toggle clicked ",
  // monthlyToggleClicked: "Monthly Toggle clicked ",
  // switchBusinessMonthlyClicked: "Switch to Businness Monthly clicked",
  // switchBusinessyearlyClicked: "Switch to Businness Yearly clicked",
  // contactSalesClicked: "Contacts Sales clicked",
  plansPricingVisited: "Plans and Pricing Visited", //

  //user management
  // searchUserClicked: "Search User clicked",
  userSelected: "User Selected",
  deleteUserClicked: "Delete User Clicked",
  confirmedDeleteClicked: "Deleation Confirmation Pop up Delete Clicked",
  cancelDeleteClicked: " Deleation Confirmation Pop up Cancel Clicked",
  addUserClicked: "Add user clicked",
  // newUserNameEntered: "New user Name entered",
  // newUserEmailEntered: "New user Email entered",
  Accesessselected: "Accesess selected",
  createUserClicked: "Create user clicked",
  createUserCancelled: "Create user canceled",
  invitationApprovalClicked: "Invitation Approval clicked",
  addInviteClicked: "Add invite clicked",
  resendInviteClicked: "Resend Invite Clicked",
  deleteInviteClicked: "Delete invite clicked ",
  userManagementPageVisited: "User Management Visited", //

  //billing
  updateCardClicked: "Update Card clicked",
  addFundsClicked: "Add Funds clicked ",
  fundAmountEntered: "Fund Amount Entered",
  purchaseClicked: "Purchase clicked",
  purchaseCancelled: "Purchase cancellled",
  editBillingClicked: "Edit Billing details clciked ",
  billingNameEntered: "Billing Contact Name entered",
  billingEmailEntered: "Billing email id entered",
  companyNameEntered: "Company Name entered",
  billingAddressEntered: "Billing Address entered ",
  countrySelectionClicked: "Country Selection clciked ",
  stateSelectionClicked: "State Selection clciked ",
  postalCodeEntered: "Postal Code entered",
  taxIdEntered: "Tax Id entered",
  updateBillingClicked: " Update billing details clicked",
  updateBillingCancelClicked: "Update billing details canceled",
  editSettingsClicked: "Edit Settings clicked ",
  autoReloadClicked: "Auto reload toggle clicked",
  reloadThresholdAmountAdded: "Reload treshold amount entered ",
  reloadAmountEntered: "Reloadamount entered ",
  saveSettingsClicked: "Save Settings clicked ",
  billingVisited: "Billing Visited", //

  //custom Model :
  addCustomModelClicked: "Add Custom model clicked",
  modelProviderAccessed: "Model Provider Dropdown accessed",
  modelNameEntered: "Model Name Entered",
  inputTokenCostEntered: "Input token cost entered ",
  outputTokenCostEntered: "Output token cost entered ",
  accessKeyEntered: "Access key id entered ",
  secretKeyEntered: "Secret Access key id entered ",
  regionNameEntered: "Region Name entered ",
  customModelAdded: " Custom model Added",
  customModelPageVisited: "Custom Model Visited", //

  //Usage Management :
  upgradePlanCLicked: "Upgrade Plan Clicked",
  previousMonthUsage: "Previous Month Usage Summary ",
  nextMonthUsage: "Next Month Usage Summary ",
  chooseSummaryVIew: " Choose Summary View ",
  usageManagementVisited: "Usage Management Visited", //

  // build
  buildPageVisited: "Build Page Visited",

  //dataset
  addDatasetCLicked: "Dataset_add_clicked",
  datasetTypeChoosed: "Dataset_type_choosed",
  dataAddSuccessfull: "Dataset_add_successful",
  datasetSelected: "Dataset_selected",
  datasetOpened: "Dataset_clicked",
  datasetHomePageLodaded: "Dataset_homepage_loaded",
  datasetDeleteClicked: "Dataset_deletion_successful ",
  datasetDeleteCancelled: "Dataset_deletion_cancelled",
  duplicateDatasetClicked: "Dataset_duplicate_successful",
  createSyntheticDatasetClicked: "Create_Synthetic_Dataset_Clicked",

  // Within Dataset
  datasetFilterSelected: "Dataset_filter_selected",
  datasetFilterApplied: "Dataset_filter_applied",
  addRowsClicked: " Dataset_addrows_clicked",
  addRowsSuccess: "Dataset_addrows_successful",
  addColumnsClicked: "Dataset_addcolumn_clicked",
  addColumnsSuccess: "Dataset_addcolumn_successful",
  updateDatasetClicked: "Dataset_update_clicked",
  updateDatasetSuccess: "Dataset_update_successful",
  datasetDownloadClicked: "Dataset_download_clicked",
  datasetRunPromptClicked: "Dataset_runprompt_clicked",
  datasetRunpromptRunClicked: "Dataset_runprompt_run_clicked",
  datasetRunEvaluationClicked: "Dataset_evaluate_clicked",
  datasetCompareClicked: "Dataset_compare_clicked",

  // feedback
  datasetAddFeedbackClicked: "Dataset_add_feedback_clicked",
  datasetSubmitFeedbackClicked: "Dataset_submit_feedback_clicked",

  //within rows
  rowSelected: "Dataset_row_selected",
  duplicateRowClicked: "Dateset_duplicate_row_clicked",
  duplicateRowSuccessful: "Dateset_duplicate_row_successful",
  addRowToDatasetClicked: "Dataset_add_row_clicked",
  addRowToNewDatasetSuccessful: "Dataset_add_row_to_new_dataset_successful",
  addRowToExistingDatasetSuccessful:
    "Dataset_add_row_to_existing_dataset_successful",
  // addRowToDatasetSuccessful: "Add Row to Dataset Successful",
  deleteRowClicked: "Dataset_delete_row_clicked",
  deleteRowSuccessful: "Dataset_detele_row_successful",
  rowEvaluationsClicked: "Dataset_row_evaluation_clicked",
  rowEvaluationsRunSuccessful: "Dataset_row_evaluation_successful",

  //within columns
  editColumnNameClicked: "Dataset_edit_column_name_clicked",
  editColumnNameSuccessful: "Dataset_edit_column_name_successful",
  editColumnTypeClicked: "Dataset_edit_column_type_clicked",
  editColumnTypeSuccessful: "Dataset_edit_column_type_successful",
  deleteColumnClicked: "Dataset_delete_column_clicked",
  deleteColumnSuccessful: "Dataset_delete_column_successful",
  columnPinnedClicked: "Dataset_column_pinned_clicked",

  //
  columnSortingClicked: "Dataset_column_sorting_clicked",
  // columnChooseClicked: "DatasetColumn Choose Clicked",
  columnDeselectionSuccessful: "Dataset_column_deselection_successful",
  columnAutosizeClicked: "Dataset_column_autosize_clicked",
  allColumnsAutosizeClicked: "Dataset_all_column_autosize_clicked",
  columnResetClicked: "Dataset_column_reset_clicked",
  //

  //annotations
  annViewed: "Dataset_annotation_viewed",
  annSelected: "Dataset_annotation_selected",
  annDelInit: "Dataset_annotation_delete_initiated",
  annDelSuccess: "Dataset_annotation_delete_successful",

  annNewViewClick: "Dataset_create_newannotation_clicked",
  annNewViewCreate: "Dataset_new_annotation_clicked",

  annPreviewViewed: "Dataset_annotation_new_view_preview_page_viewed",
  annPreviewSkipped: "Dataset_annotation_new_view_preview_skipped",
  annPreviewReset: "Dataset_annotation_new_view_preview_reset",
  annPreviewSuccess: "Dataset_annotation_new_view_preview_successful",

  annStaticFieldAdd: "Dataset_annotation_new_view_static_field_addition",
  annResponseFieldAdd: "Dataset_annotation_new_view_response_field_add",
  annNewLabelClick: "Dataset_annotation_new_view_new_label_clicked",
  annNewLabelCreate: "Dataset_annotation_new_view_new_label_created",
  // annNumLabelCreate: "Annotation New View Numeric Label Created",
  // annTextLabelCreate: "Annotation New View Text Label Created",
  // annCatLabelCreate: "Annotation New View Categorical Label Created",
  // annStarLabelCreate: "Annotation New View Star Label Created",
  // annThumbLabelCreate: "Annotation New View Thumbs Label Created",

  //annotations
  // optViewed: "Optimization Viewed",
  optDatasetSelect: "Dataset_optimized_selected",

  //experiments :
  expViewed: "Dataset_experiment_viewed",
  expSelected: "Dataset_experiment_selected",
  // expSearched: "Experiment Searched",
  expRowSelected: "Dataset_experiment_row_selected",
  expRowDeleted: "Dataset_experiment_row_deleted",
  expRowReRunClick: "Dataset_experiment_row_re-run_clicked",
  expRowReRunSuccess: "Dataset_experiment_row_re-run_successful",
  expDownloadClicked: "Dataset_experiment_download_clicked",
  expWinnerClick: "Dataset_experiment_winner_clicked",
  expWinnerSelect: "Dataset_experiment_winner_selected",

  //summary
  summaryViewed: "Dataset_summarypage_loaded",

  //run prompt
  runPromptClicked: "Dataset_run_prompt_clicked",
  runPromptSuccessful: "Dataset_run_prompt_successful",
  runPromptTestClicked: "Dataset_run_prompt_test_clicked",
  runPromptTestSuccessful: "Dataset_run_prompt_test_successful",
  datasetImportPromptClicked: "Dataset_importprompt_clicked",
  datasetGeneratePromptClicked: "Dataset_generateprompt_clicked",
  datasetSaveTemplateClicked: "Dataset_savetemplate_clicked",

  // evaluate
  datasetAddevalsClicked: "Dataset_addevals_clicked",

  //run experiment
  // runExperimentClicked: "Dataset_experiments_clicked",
  // runExperimentSuccessful: "Run Experiment Successful",
  // runExperimentAddPromptClicked: "Run Experiment Add Prompt Clicked",

  //run optimization
  // optimizeClicked: "Dataset_optimization_clicked",
  optimizeSuccessful: "Dataset_optimize_successful",
  // optimizeWithPromptSuccessful: "Optimize with Prompt Successful",
  optimizeWithColumnSuccessful: "Dataset_optimize_column_successful",
  // optimizeAddPromptClicked: "Optimize Add Prompt Clicked",

  //dataset additions
  derivedDatasetsViewed: "Dataset_derived_viewed",
  derivedDatasetCreated: "Dataset_derived_created",
  derivedDatasetOpened: "Dataset_derived_opened",
  addAsNewDatasetClicked: "Dataset_derived_add_clicked",
  ddNewDatasetCreated: "Dataset_derived_created",
  datasetFromSDKClicked: "Dataset_from_sdk_clicked",
  datasetFromSDKCreated: "Dataset_from_sdk_created",
  rowFromSDKCreated: "Row from SDK Created", //nned to get
  datasetFromExistingDatasetClicked: "Dataset_from_existing_dataset_clicked",
  datasetFromExistingDatasetCreated: "Dataset_from_existing_dataset_created",
  // datasetFromProjectsClicked: "Dataset from Projects Clicked",
  // datasetFromProjectsCreated: "Dataset from Projects Created",
  syntheticDatasetCreationClicked:
    "Dataset_from_synthetic_data_creation_clicked",
  syntheticDatasetCreationSuccessful:
    "Dataset_from_synthetic_data_creation_successful",
  syntheticDatasetCreationSuccessfulColumn:
    "Dataset_from_synthetic_data_creation_successful_column",
  syntheticDatasetNewPropertyCreated:
    "Dataset_from_synthetic_data_property_created",
  datasetFromHuggingFaceClicked: "Dataset_from_hugging_face_clicked",
  datasetFromHuggingFaceSuccessful:
    "Dataset_from_hugging_face_clicked_successful",
  datasetManualAdditionClicked: "Dataset_from_manual_addition_clicked",
  datasetManualAdditionSuccessful: "Dataset_from_manual_addition_successful",
  manualDatasetColumnAdditionSuccessful:
    "Dataset_from_manual_addition_column_successful",
  datasetFromJSONCSVClicked: "Dataset_from_JSON/CSV_clicked",
  datasetFromJSONCSVSuccessful: "Dataset_from_JSON/CSV_successful",

  // trackEvent(Events.expRowSelected, {
  //         [PropertyName.method]: "add from sdk",
  //       });
  // trackEvent(Events.expSelected, {
  //   datasetId: displayedRows.map((item) => item.dataset),
  //   experimentName : displayedRows.map((item) => item.name)
  // });
  //const currentDataset = datasetList?.find((v) => v.datasetId === dataset);

  // import { trackEvent, Events, PropertyName } from "src/utils/Mixpanel";

  // const debounceTrackEvent = useCallback(
  //   debounce((value) => {
  //     trackEvent(Events.savedPromptSearched, {
  //       [PropertyName.formFields]: ({ query: value }),
  //     });
  //   }, 500),
  //   []
  // );

  // const { dataset } = useParams();
  //   const { data } = useDevelopDatasetList();

  //   const currentDataset = data?.find((d) => d.datasetId === dataset)?.name;

  // debounceTrackEvent(e.target.value);

  // trackEvent(Events.dataAddSuccessfull, {
  //         [PropertyName.method]: "add from sdk",
  //       });
  // import debounce from "lodash/debounce";

  createModelStart: "Create Model Start",
  createModelComplete: "Create Model Complete",

  metricPerformancePage: "Metric Performance Page",
  metricPerformanceMetricChange: "Metric Performance - Metric Change",
  metricPerformanceEnvironmentChange: "Metric Performance - Environment Change",
  metricPerformanceModelVersionChange:
    "Metric Performance - Model Version Change",
  metricPerformanceSelectedTagChange:
    "Metric Performance - Selected Tag Change",
  metricPerformanceAggregationChange: "Metric Performance - Aggregation Change",
  metricPerformanceDateRangeChange: "Metric Performance - Date Range Change",
  metricPerformanceExportClick: "Metric Performance - Export Click",
  metricPerformanceSortChange: "Metric Performance - Sort Change",

  customMetricPage: "Custom Metric Page",
  customMetricSearch: "Custom Metric - Search",
  customMetricCreateStart: "Custom Metric Create Start",
  customMetricCreateComplete: "Custom Metric Create Complete",
  customMetricEditStart: "Custom Metric Edit Start",
  customMetricEditComplete: "Custom Metric Edit Complete",
  customMetricPaginationClicked: "Custom Metric Pagination Clicked",

  datasetsPage: "Datasets Page",
  datasetsPageEditColumnStart: "Datasets Page - Edit Column Start",
  datasetsPageEditColumnComplete: "Datasets Page - Edit Column Complete",
  datasetsPageFilterStart: "Datasets Page - Filter Start",
  datasetsPageFilterApplied: "Datasets Page - Filter Applied",
  datasetsPageSortStart: "Datasets Page - Sort Start",
  datasetsPageSortApplied: "Datasets Page - Sort Applied",
  datasetsPageAddDatasetStart: "Datasets Page - Add Dataset Start",
  datasetsPageOptimizeDatasetStart: "Datasets Page - Optimize Dataset Start",
  datasetsPageOptimizeDatasetClose: "Datasets Page - Optimize Dataset Close",
  datasetsPageOptimizeDatasetFormOpen:
    "Datasets Page - Optimize Dataset Form Open",
  datasetsPageOptimizeDatasetFormComplete:
    "Datasets Page - Optimize Dataset Form Complete",

  datasetDetailPage: "Dataset Detail Page",
  datasetDetailPageEditColumnStart: "Dataset Detail Page - Edit Column Start",
  datasetDetailPageEditColumnComplete:
    "Dataset Detail Page - Edit Column Complete",
  datasetDetailPageFilterStart: "Dataset Detail Page - Filter Start",
  datasetDetailPageFilterApplied: "Dataset Detail Page - Filter Applied",
  datasetDetailPageSortStart: "Dataset Detail Page - Sort Start",
  datasetDetailPageSortApplied: "Dataset Detail Page - Sort Applied",

  optimizePage: "Optimize Page",
  optimizePageEditColumnStart: "Optimize Page - Edit Column Start",
  optimizePageEditColumnComplete: "Optimize Page - Edit Column Complete",
  optimizePageOptimizeDatasetFormOpen:
    "Optimize Page - Optimize Dataset Form Open",
  optimizePageOptimizeDatasetFormComplete:
    "Optimize Page - Optimize Dataset Form Complete",
  optimizePageViewOptimizationInfo: "Optimize Page - View Optimization Info",

  optimizeDetailPage: "Optimize Detail Page",
  optimizeDetailPageResult: "Optimize Detail Page - Result",
  optimizeDetailPageExplore: "Optimize Detail Page - Explore",
  optimizeDetailPageEditColumnStart: "Optimize Detail Page - Edit Column Start",
  optimizeDetailPageEditColumnComplete:
    "Optimize Detail Page - Edit Column Complete",
  optimizeDetailPageViewDetailDrawer:
    "Optimize Detail Page - View Detail Drawer",
  optimizeDetailPageCopyPrompt: "Optimize Detail Page - Copy Prompt",

  configPage: "Config Page",
  configConfigureDefaultDatasetStart:
    "Config - Configure Default Dataset Start",
  configConfigureDefaultDatasetComplete:
    "Config - Configure Default Dataset Complete",
  configConfigureDefaultMetric: "Config - Configure Default Metric",
  configDeleteModelStart: "Config - Delete Model Start",
  configDeleteModelComplete: "Config - Delete Model Complete",

  // docsClicked: "Docs Clicked ",

  // //Project Events
  // projectViewToggles: "Project View Toggle",
  // installDependenciesCopied: "Install Dependencies Copied",
  // setupTelemetryCopied: "Setup Telementry Copied",
  // telemetryForSpecificProviderCopied: "Telemetry For Specific Provider Copied",
  // projectLandingPageVisited: "Project Landing Page Visited",
  // apikeys: "API Keys Copied",

  //Project Lists
  newProjectClicked: "Prototype_new_project_clicked",
  searchProjectClicked: "Prototype_search_project_clicked",
  projectSelected: "Prototype_project_selected",
  projectSort: "Prototype_project_sort",
  projectListsPageVisited: "Prototype_project_page_visited",

  // Inside a project
  pExperimentRunSelected: "Prototype_run_selected",
  pExperimentWinnerSettingsApplied: "Prototype_run_winner_settings_applied",
  pExperimentColumnFilterApplied: "Prototype_run_column_filter_applied",
  pExperimentProjectShared: "Prototype_run_project_shared",
  pExperimentCompareRunClicked: "Prototype_run_compare_clicked",
  insideProjectLandingPageVisited: "Prototype_landing_page_visited",

  // Compare Runs
  runsSelected: "Prototype_runs_selected",
  evalsSelected: "Prototype_evals_selected",

  // Annotations
  modifyAnnotationsClicked: "Prototype_modify_annotations_clicked",
  projectAnnotation: {
    numeric: "Prototype_annotation_new_view_numeric_label_created",
    text: "Prototype_annotation_new_view_text_label_created",
    categorical: "Prototype_annotation_new_view_categorical_label_created",
    star: "Prototype_annotation_new_view_star_label_created",
    thumbs_up_down:
      "Prototype_annotation_new_thumbs_up_down_numeric_label_created",
  },

  //Inside a run
  spanTracesToggle: "Prototype_run_span_traces_toggle",
  filterApplied: "Prototype_run_filter_applied",
  actionsEvalsToggle: "Prototype_run_actions_evals_toggle",
  insideRunsPageVisited: "Prototype_run_page_visited",

  // Inside Project Observe
  pObserveShelfSelection: "P - Observe Shelf Selection",
  pObserveFilterApplied: "P - Observe Filter applied ",
  pObserveRefreshClicked: "P - Observe Refresh clicked",
  pObserveCompareRunClicked: "Observe_compare_clicked",
  pObserveColoumnFilterApplied: "P - Observe Coloumn Filter applied ",
  pObserveProjectShared: "P - Observe Project shared",
  pObserveInsideProjectLandingPageVisited:
    "P - Observe Inside Project Landing Page Visited",
  observeTabsClicked: {
    sessions: "Observe_sessiontab_clicked",
    alerts: "Observe_alertstab_clicked",
    "evals-tasks": "Observe_tasktab_clicked",
    charts: "Observe_chartstab_clicked",
  },
  observeDatechangeClicked: "Observe_datechange_clicked",

  // Project setting
  deleteProjectClicked: "Observe_delete_project_clicked",
  projectSettingsPageVisited: "Observe_project_settings_page_visited",

  // LLM Tracing
  observeTraceidClicked: "Observe_traceid_clicked",
  observeSpanidClicked: "Observe_spanid_clicked",
  observeGraphPropertySelected: "Observe_graph_property_selected",

  // Agix Tracing
  agixTraceInsightsOpened: "agix_trace_insights_opened",
  agixTraceInsightsClosed: "agix_trace_insights_closed",
  agixSpanClicked: "agix_span_clicked",
  agixMetricChipClicked: "agix_metric_chip_clicked",

  // Insights hub (sections/insights-hub). Properties: project_id (null on the
  // "pick a project" page), tab; a tab change sends from_tab and to_tab.
  insightsHubViewed: "insights_hub_viewed",
  insightsHubTabChanged: "insights_hub_tab_changed",
  // Topics (sections/topics/explore). Properties: project_id, lens. A
  // topic page sends topics_topic_opened however it opens; a hand-off also
  // sends `to` (ask or reports).
  topicsTopicOpened: "topics_topic_opened",
  topicsBridgeClicked: "topics_bridge_clicked",
  // The change explainer (sections/topics/why). Ids and fixed words
  // only, never the explanation's text: viewed sends project_id,
  // explanation_id, verdict_kind, family and confidence; a chip opened sends
  // project_id, explanation_id, source (the lane) and state; the verdict's
  // action clicked sends project_id, explanation_id, action and verdict_kind.
  whyExplainerViewed: "why_explainer_viewed",
  whyChipOpened: "why_chip_opened",
  whyActionClicked: "why_action_clicked",

  // Sessions
  observeSessionidClicked: "Observe_sessionid_clicked",

  // Charts
  durationSelected: "Observe_charts_duration_selected",
  timeframeSelected: "Observe_charts_timeframe_selected",
  hover: "Observe_charts_hover",
  selectionChoosen: "Observe_charts_selection_choosen",
  chartsPageVisited: "Observe_charts_page_visited",

  // monitors

  // createNewMonitorClicked: "Create New Monitor Clicked",
  // monitorRenamed: "Monitor Renamed",
  // monitorSettingsSubmitted: "Monitor Settings Submitted",
  // monitorsPageVisited: "Monitors Page Visited",

  // dataset addition

  // derivedDatasetsViewed: "Derived Datasets Viewed",
  // derivedDatasetCreated: "Derived Dataset Created",
  // derivedDatasetOpened: "Derived Dataset Opened",
  // addAsNewDatasetClicked: "Add As New Dataset Clicked",
  // ddNewDatasetCreated: "DD New Dataset Created",
  // datasetFromSDKClicked: "Dataset from SDK Clicked",
  // datasetFromSDKCreated: "Dataset from SDK Created",
  // rowFromSDKCreated: "Row from SDK Created",
  // datasetFromExistingDatasetClicked: "Dataset from Existing Dataset Clicked",
  // datasetFromExistingDatasetCreated: "Dataset from Existing Dataset Created",
  // datasetFromProjectsClicked: "Dataset from Projects Clicked",
  // datasetFromProjectsCreated: "Dataset from Projects Created",
  // syntheticDatasetCreationClicked: "Synthetic Dataset Creation Clicked",
  // syntheticDatasetCreationSuccessful: "Synthetic Dataset Creation Successful",
  // syntheticDatasetCreationSuccessfulColumn:
  //   "Synthetic Dataset Creation Successful Column",
  // syntheticDatasetNewPropertyCreated: "Synthetic Dataset New Property Created",
  // datasetFromHuggingFaceClicked: "Dataset from Hugging Face Clicked",
  // datasetFromHuggingFaceSuccessful: "Dataset from Hugging Face Successful",
  // datasetManualAdditionClicked: "Dataset Manual Addition Clicked",
  // datasetManualAdditionSuccessful: "Dataset Manual Addition Successful",
  // manualDatasetColumnAdditionSuccessful:
  //   "Manual Dataset Column Addition Successful",
  // datasetFromJSONCSVClicked: "Dataset from JSON/CSV Clicked",
  // datasetFromJSONCSVSuccessful: "Dataset from JSON/CSV Successful",

  // Navgation Action
  navigationDatasetClicked: "Navigation_dataset_clicked",
  navigationPromptClicked: "Navigation_prompt_clicked",
  navigationPrototypeClicked: "Navigation_prototype_clicked",
  navigationObserveClicked: "Navigation_observe_clicked",
  navigationKnowledgebaseClicked: "Navigation_knowledgebase_clicked",
  navigationEvalsClicked: "Navigation_evals_clicked",
  navigationAlertDefinitionClicked: "Navigation_agentdefinition_clicked",
  navigationScenariosClicked: "Navigation_scenarios_clicked",
  navigationPersonasClicked: "Navigation_personas_clicked",
  navigationSimulationAgentClicked: "Navigation_simagent_clicked",
  navigationRunTestsClicked: "Navigation_runtest_clicked",

  // evals navigation section
  evalsEvalClicked: "Evals_eval_clicked",
  evalsSearchSubmitted: "Evals_search_submitted",
  evalsPlaygroundClicked: "Evals_playground_clicked",
  evalsPlaygroundEvaluateClicked: "Evals_playground_evaluate_clicked",
  evalsUsagetabClicked: "Evals_Usagetab_Clicked",
  usageConfigClicked: "Usage_config_clicked",
  usageSaveConfigClicked: "Usage_save_config_clicked",
  usageConfigEvaluateClicked: "Usage_config_evaluate_clicked",
  usageLogIdClicked: "Usage_log_id_clicked",
  usageEvalClicked: "Usage_eval_clicked",
  evalsPageLoaded: "Evals_page_loaded",
  usageConfigPageLoaded: "Usage_config_page_loaded",

  // prompt workbench
  promptCreateClicked: "Prompt_create_clicked",
  promptTemplateCreated: "Prompt_template_created",
  promptCreateNewClicked: "Prompt_create_new_clicked",
  promptRunPromptClicked: "Prompt_run prompt_clicked",
  promptSelectModelClicked: "Prompt_select_model_clicked",
  promptSelectToolsClicked: "Prompt_select_tools_clicked",
  promptParamsClicked: "Prompt_params_clicked",
  promptEvaluationToggled: "Prompt_evaluation_toggled",
  promptVersionHistoryClicked: "Prompt_version_history_clicked",
  promptVariablesClicked: "Prompt_variables_clicked",
  promptGeneratepromptClicked: "Prompt_generateprompt_clicked",
  promptAttachmediaClicked: "Prompt_attachmedia_clicked",
  promptSavemediaClicked: "Prompt_savemedia_clicked",
  promptCompareClicked: "Prompt_compare_clicked",
  promptImprovePromptClicked: "Prompt_improveprompt_clicked",
  promptSaveClicked: "Prompt_save_clicked",
  promptCommitClicked: "Prompt_commit_clicked",

  promptAddNewFolderClicked: "Prompt_add_new_folder_clicked",
  promptMyTemplatesClicked: "Prompt_mytemplates_clicked",
  promptTemplateIdClicked: "Prompt_template_id_clicked",
  promptUseThisTemplateClicked: "Prompt_usethistemplate_clicked",
  promptUseTemplateClicked: "Prompt_usetemplate_clicked",
  promptRenameClicked: "Prompt_rename_clicked",
  promptMoveClicked: "Prompt_move_clicked",
  promptMoveConfirmed: "Prompt_move_confirmed",
  promptDeleteClicked: "Prompt_delete_clicked",
  promptSortClicked: "Prompt_sort_clicked",
  promptNewFolderCreateClicked: "Prompt_new_folder_create_clicked",
  promptNewPromptModeSelected: "Prompt_newprompt_mode_selected",
  promptSaveAsTemplateClicked: "Prompt_save_as_template_clicked",
  promptSaveAsTemplateConfirmed: "Prompt_save_as_template_confirmed",
  promptRenameSaveConfirmed: "Prompt_rename_save__confirmed",
  promptDeleteConfirmed: "Prompt_delete_confirmed",

  // alerts
  navigationAlertTabClicked: "Navigation_alert_tab_clicked",
  createNewAlertClicked: "Create_new_alert_clicked",
  alertHomepageLoaded: "Alert_homepage_loaded",
  alertMuteClicked: "Alert_mute_clicked",
  alertTypeClicked: "Alert_type_selected",
  createAlertConfirmed: "Create_alert_confirmed",
  alertClicked: "Alert_clicked",
  alertConfigLoaded: "Alert_config_loaded",
  alertEditClicked: "Alert_edit_clicked",
  alertViewTracesClicked: "Alert_viewtraces_clicked",
  alertIssueResolvedClicked: "Alert_issue_resolved_clicked",

  // Agent definition
  addAgentDefClicked: "Add_agent_def_clicked",
  createAgentDefClicked: "Create_agent_def_clicked",
  agentDefClicked: "Agent_def_clicked",
  updateAgentDefClicked: "Update_agent_def_clicked",
  deleteAgentDefClicked: "Delete_agent_def_clicked",
  docLinkClicked: "doc_link_clicked",

  // Scenario
  scenarioAddClicked: "Scenario_add_clicked",
  scenarioCreateClicked: "Scenario_create_clicked",
  scenarioNameClicked: "Scenario_name_clicked",

  // Simulator agent
  simulatorAgentAddClicked: "Simulator_agent_add_clicked",
  simulatorAgentBasicSettingClicked: "Simulator_agent_basic setting_clicked",
  simulatorAgentConversationClicked: "Simulator_agent_conversation_clicked",
  simulatorAgentVoiceSpeechClicked: "Simulator_agent_voicespeech_clicked",
  simulatorAgentCreatesimClicked: "Simulator_agent_createsim_clicked",
  simulatorAgentEditsimSubmitted: "Simulator_agent_editsim_submitted",
  simulatorAgentEditClicked: "Simulator_agent_edit_clicked",
  simulatorAgentDefinitionClicked: "Simulator_agent_definition_clicked",

  //run tests
  runTestCreatenewtaskClicked: "Run_test_createnewtask_clicked",
  runTestTaskClicked: "Run_test_task_clicked",
  runTestCallLogsClicked: "Run_test_call_logs_clicked",
  runTestTestrunClicked: "Run_test_testrun_clicked",
  runTestRuntestClicked: "Run_test_runtest_clicked",
  runTestEvalClicked: "Run_test_eval_clicked",
  runTestAddEvalClicked: "Run_test_add_eval_clicked",
  runTestCreateTestClicked: "Run_test_createtest_clicked",
  runTestViewTranscriptClicked: "Run_test_view_transcript_clicked",
  runTestRunRowClicked: "Run_test_run_row_clicked",

  //workspace events
  workspaceSettingsClicked: "Workspace_settings_clicked",
  workspaceInviteMembersClicked: "Workspace_invitemembers_clicked",
  workspaceSendInviteClicked: "Workspace_send_invite_clicked",
  logoutClicked: "Logout_clicked",
  logoutConfirmed: "Logout_confirmed",
  workspaceCreateClicked: "Workspace_create_workspaces_clicked",
  workspaceCreateRequestSubmitted:
    "Workspace_create_workspaces_request_submitted",
  workspaceNewWorkspaceSelected: "Workspace_new_workspace_selected",

  //launch waitlist
  waitlistViewed: "waitlist_viewed",
  waitlistPostClicked: "waitlist_post_clicked",
  waitlistPostSubmitted: "waitlist_post_submitted",
  waitlistCallClicked: "waitlist_call_clicked",

  // Simulate environment build funnel
  simulateBuildDrawerOpened: "simulate_build_drawer_opened",
  simulateBuildPathSelected: "simulate_build_path_selected",
  simulateBuildSourcePrepared: "simulate_build_source_prepared",
  simulateBuildPreflightCompleted: "simulate_build_preflight_completed",
  simulateBuildSubmitted: "simulate_build_submitted",

  // Onboarding API key & first trace
  onboardingStartHereClicked: "onboarding_start_here_clicked",
  onboardingApiKeyCreated: "onboarding_api_key_created",
  onboardingNextStepClicked: "onboarding_next_step_clicked",

  // Multi-region sandbox waitlist / access request
  sandboxMultiRegionRequestOpened: "sandbox_multi_region_request_opened",
  sandboxMultiRegionAccessRequested: "sandbox_multi_region_access_requested",
};

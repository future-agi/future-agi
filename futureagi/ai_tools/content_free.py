"""Tools whose results never carry content from stored records.

Content from stored records is treated as data. Every tool, native or from the
API catalog, counts as returning such content unless its name is listed here
(see ``ai_tools.base.BaseTool.returns_stored_content``). When a tool that is
not listed runs in a Falcon turn, its result is wrapped as data and tools that
change data are held for the rest of that turn (``ee.falcon_ai.tool_guard``).

A name belongs here only when the code that builds the tool's result was read
and no field in it is free text that a member below Admin, an end user of the
customer's application, or an outside system can write. Schema, taxonomy
constants, counts, ids, flags and the platform's own documentation qualify;
names, descriptions, tags, notes, messages and record values do not. Each
entry says why it qualifies. A new tool stays off this list until someone
has done the same check.

Considered and left off: ``read_schema`` and ``read_taxonomy`` (both list
eval template names and descriptions), ``whoami``, ``list_workspaces``,
``get_workspace``, ``list_projects`` and ``get_project`` (names, tags and
metadata), ``get_usage_overview``, ``get_gateway_analytics``,
``get_dataset_prompt_stats`` and ``cancel_sql`` (output not checked field by
field).
"""

CONTENT_FREE_TOOLS = frozenset(
    {
        # Native tools.
        #
        # ask_docs, get_docs_page, search_docs: the answer comes from the
        # docs-agent service over the platform's own documentation
        # (ai_tools/tools/docs/_proxy.py). Only the question, path or query is
        # sent; no organization, workspace or record id, so nothing from the
        # organization's records can come back.
        "ask_docs",
        "get_docs_page",
        "search_docs",
        # render_widget: returns the widget configuration the model itself
        # sent, plus a generated id and a default position. It reads nothing.
        "render_widget",
        # API catalog tools.
        #
        # get_sql_catalog: tracer/views/sql_query.py SQLQueryViewSet.catalog
        # returns the catalog version, fixed dataset and column names with
        # their descriptions (constants in tracer/sql_workbench/catalog.py),
        # the vetted example queries (constants in examples.py), row and window
        # limits, a can_save flag, and fixed availability reasons.
        "get_sql_catalog",
        # get_agent_connect_availability: one boolean, reading_enabled.
        "get_agent_connect_availability",
    }
)

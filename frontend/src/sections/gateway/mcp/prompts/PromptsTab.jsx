import React, { useCallback, useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import CircularProgress from "@mui/material/CircularProgress";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import {
  GatewayDetailDrawer,
  GatewayEmptyState,
  GatewayFilterBar,
  GatewayGrid,
  GatewayStatusChip,
} from "../../components/frame";
import KeyValueList from "../components/KeyValueList";
import SectionTitle from "../components/SectionTitle";
import { GATEWAY_MONO } from "../../utils/fonts";
import StackedCardsSkeleton from "../../components/StackedCardsSkeleton";
import StackedRowCards from "../../components/StackedRowCards";
import useCardLayout from "../../components/useCardLayout";
import { useGetMCPPrompt, useMCPPrompts } from "../hooks/useMCPConfig";
import { emptyListText } from "../utils";
import RuntimeNotice from "../runtimeNotice";

const ROW_HEIGHT = 40;

const argumentList = (prompt) => {
  const args = prompt?.arguments || [];
  if (args.length === 0) return "—";
  return args.map((a) => (a.required ? `${a.name}*` : a.name)).join(", ");
};

function extractErrorMessage(err, fallback) {
  return (
    err?.response?.data?.message ||
    err?.response?.data?.error ||
    err?.message ||
    fallback
  );
}

function renderMessageContent(content) {
  if (!content) return "";
  if (typeof content === "string") return content;
  if (typeof content.text === "string") return content.text;
  return JSON.stringify(content, null, 2);
}

// The prompt templates the org's MCP servers expose (prompts/list through the
// gateway), with an interactive prompts/get preview drawer.
const PromptsTab = ({ gatewayId, runtimeOff = false }) => {
  const { data, isLoading, isError } = useMCPPrompts(gatewayId, {
    enabled: !runtimeOff,
  });
  const getPrompt = useGetMCPPrompt();
  const cards = useCardLayout();
  const [search, setSearch] = useState("");
  const [open, setOpen] = useState(null);
  const [argValues, setArgValues] = useState({});
  const [validationError, setValidationError] = useState("");

  const openPrompt = useCallback(
    (prompt) => {
      setOpen(prompt);
      setArgValues({});
      setValidationError("");
      getPrompt.reset();
    },
    [getPrompt],
  );

  const handleClose = useCallback(() => {
    setOpen(null);
    setArgValues({});
    setValidationError("");
    getPrompt.reset();
  }, [getPrompt]);

  const handleRenderPrompt = useCallback(() => {
    if (!open || !gatewayId || runtimeOff) return;
    const missing = (open.arguments || [])
      .filter((a) => a.required && !String(argValues[a.name] ?? "").trim())
      .map((a) => a.name);
    if (missing.length > 0) {
      setValidationError(
        `Missing required argument${missing.length > 1 ? "s" : ""}: ${missing.join(", ")}`,
      );
      return;
    }
    setValidationError("");
    const payloadArgs = {};
    for (const arg of open.arguments || []) {
      const val = argValues[arg.name];
      if (val !== undefined && val !== "") {
        payloadArgs[arg.name] = String(val);
      }
    }
    getPrompt.mutate({
      gatewayId,
      name: open.name,
      arguments: payloadArgs,
    });
  }, [argValues, gatewayId, getPrompt, open, runtimeOff]);

  const prompts = useMemo(() => data || [], [data]);
  const shown = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return prompts;
    return prompts.filter((p) =>
      [p.name, p.description, p.server_id, argumentList(p)]
        .join(" ")
        .toLowerCase()
        .includes(q),
    );
  }, [prompts, search]);

  const columnDefs = useMemo(
    () => [
      {
        headerName: "Prompt",
        colId: "name",
        field: "name",
        minWidth: 200,
        flex: 1.2,
      },
      {
        headerName: "Server",
        colId: "server",
        field: "server_id",
        minWidth: 140,
      },
      {
        headerName: "Arguments",
        colId: "arguments",
        valueGetter: ({ data: row }) => argumentList(row),
        minWidth: 180,
      },
      {
        headerName: "Description",
        colId: "description",
        field: "description",
        valueFormatter: ({ value }) => value || "—",
        tooltipField: "description",
        minWidth: 220,
        flex: 1.4,
      },
    ],
    [],
  );

  if (isError && !runtimeOff) {
    return (
      <GatewayEmptyState
        icon="inbox"
        title={emptyListText(true, [], "prompts")}
        description="Nothing is shown until the gateway answers."
      />
    );
  }

  if (!runtimeOff && !isLoading && prompts.length === 0) {
    return (
      <GatewayEmptyState
        icon="inbox"
        title="No prompts"
        description="None of the organization's MCP servers lists a prompt template."
      />
    );
  }

  const promptResult = getPrompt.data;
  const promptError = getPrompt.isError
    ? extractErrorMessage(getPrompt.error, "Failed to render prompt.")
    : promptResult?.error || null;
  const messages = Array.isArray(promptResult?.messages)
    ? promptResult.messages
    : [];

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
      {runtimeOff && <RuntimeNotice />}
      <GatewayFilterBar
        search={search}
        onSearchChange={setSearch}
        searchPlaceholder="Search prompts"
      />
      {!isLoading && shown.length === 0 ? (
        <GatewayEmptyState
          variant={search ? "no-results" : "no-data"}
          title="No prompts in this view."
          description={
            runtimeOff && prompts.length === 0
              ? "No previously loaded prompts are available."
              : undefined
          }
          actionLabel="Clear search"
          onAction={search ? () => setSearch("") : undefined}
        />
      ) : cards && isLoading ? (
        <StackedCardsSkeleton />
      ) : cards ? (
        <StackedRowCards
          aria-label="Prompts"
          rows={shown}
          getId={(row) => `${row.server_id}:${row.name}`}
          onOpen={openPrompt}
          renderTitle={(row) => row.name}
          renderMeta={(row) => [
            row.server_id ? `Server: ${row.server_id}` : null,
            (row.arguments || []).length
              ? `Arguments: ${argumentList(row)}`
              : null,
            row.description,
          ]}
        />
      ) : (
        <GatewayGrid
          rowData={isLoading ? undefined : shown}
          loading={isLoading}
          columnDefs={columnDefs}
          stateKey="gateway-mcp-prompts"
          getRowId={(params) => `${params.data.server_id}:${params.data.name}`}
          onRowClicked={(event) => openPrompt(event.data)}
          rowStyle={{ cursor: "pointer" }}
          height={Math.min(
            Math.max(ROW_HEIGHT * Math.max(shown.length, 3) + 42, 200),
            560,
          )}
        />
      )}

      <GatewayDetailDrawer
        open={Boolean(open)}
        onClose={handleClose}
        title={open?.name || ""}
        subtitle="MCP prompt"
      >
        {open && (
          <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
            <KeyValueList
              rows={[
                { label: "Server", value: open.server_id || "—" },
                { label: "Description", value: open.description || "—" },
              ]}
            />
            <SectionTitle title="Arguments" component="h3" />
            {(open.arguments || []).length === 0 ? (
              <Typography typography="s2" color="text.secondary">
                No arguments are listed for this prompt.
              </Typography>
            ) : (
              (open.arguments || []).map((arg) => (
                <Box
                  key={arg.name}
                  sx={{
                    display: "flex",
                    flexDirection: "column",
                    gap: 0.75,
                    py: 0.75,
                    borderTop: "1px solid",
                    borderColor: "divider",
                  }}
                >
                  <Box
                    sx={{
                      display: "flex",
                      alignItems: "center",
                      gap: 1,
                      flexWrap: "wrap",
                    }}
                  >
                    <Typography
                      typography="s1"
                      sx={{ fontFamily: GATEWAY_MONO }}
                    >
                      {arg.name}
                    </Typography>
                    {arg.required && (
                      <GatewayStatusChip
                        tone="neutral"
                        label="Required"
                        showIcon={false}
                      />
                    )}
                    {arg.description && (
                      <Typography typography="s2" color="text.secondary">
                        {arg.description}
                      </Typography>
                    )}
                  </Box>
                  <TextField
                    size="small"
                    fullWidth
                    label={arg.name}
                    required={Boolean(arg.required)}
                    placeholder={arg.description || `Enter ${arg.name}`}
                    value={argValues[arg.name] ?? ""}
                    onChange={(e) => {
                      setValidationError("");
                      setArgValues((prev) => ({
                        ...prev,
                        [arg.name]: e.target.value,
                      }));
                    }}
                  />
                </Box>
              ))
            )}
            <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
              <Button
                variant="contained"
                color="primary"
                size="small"
                disabled={runtimeOff || getPrompt.isPending || !gatewayId}
                onClick={handleRenderPrompt}
              >
                {getPrompt.isPending ? "Rendering..." : "Render prompt"}
              </Button>
            </Box>
            {runtimeOff && (
              <Alert severity="info">
                Rendering prompts requires a connected MCP runtime.
              </Alert>
            )}
            {validationError && (
              <Alert severity="warning">{validationError}</Alert>
            )}
            {getPrompt.isPending && (
              <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
                <CircularProgress size={16} />
                <Typography typography="s2" color="text.secondary">
                  Rendering prompt...
                </Typography>
              </Box>
            )}
            {promptError && <Alert severity="error">{promptError}</Alert>}
            {!getPrompt.isPending && !promptError && promptResult && (
              <Box sx={{ display: "flex", flexDirection: "column", gap: 1.25 }}>
                <SectionTitle title="Preview" component="h3" />
                {promptResult.description && (
                  <Typography typography="s2" color="text.secondary">
                    {promptResult.description}
                  </Typography>
                )}
                {messages.length === 0 ? (
                  <Typography typography="s2" color="text.secondary">
                    Prompt returned no messages.
                  </Typography>
                ) : (
                  messages.map((msg, idx) => (
                    <Box
                      key={`${msg.role || "msg"}-${idx}`}
                      data-testid="mcp-prompt-rendered-message"
                      sx={{
                        display: "flex",
                        flexDirection: "column",
                        gap: 0.75,
                        p: 1.5,
                        border: "1px solid",
                        borderColor: "divider",
                        borderRadius: 1,
                      }}
                    >
                      <Box>
                        <GatewayStatusChip
                          tone="neutral"
                          label={msg.role || "message"}
                          showIcon={false}
                        />
                      </Box>
                      <Box
                        component="pre"
                        sx={{
                          m: 0,
                          p: 1,
                          borderRadius: 1,
                          bgcolor: "action.hover",
                          fontFamily: GATEWAY_MONO,
                          fontSize: "0.8125rem",
                          whiteSpace: "pre-wrap",
                          wordBreak: "break-word",
                        }}
                      >
                        {renderMessageContent(msg.content)}
                      </Box>
                    </Box>
                  ))
                )}
              </Box>
            )}
          </Box>
        )}
      </GatewayDetailDrawer>
    </Box>
  );
};

PromptsTab.propTypes = {
  runtimeOff: PropTypes.bool,
  gatewayId: PropTypes.string,
};

export default PromptsTab;

import PropTypes from "prop-types";
import { useRef, useState } from "react";
import { Alert, Box, Button, Stack, Typography } from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import {
  harnessIdempotencyKey,
  sendHarnessConversationMessage,
} from "src/api/harness/harness";
import { useUploadDesignDocument } from "src/api/simulate-environments/designDocuments";
import {
  sourceSummaryKey,
  useActiveEnvironmentSourceReview,
  useCreateSourceReview,
  useEnvironmentSourceReview,
  useSourceCapabilities,
} from "src/api/simulate-environments/sourceImports";
import { draftsKey } from "src/api/simulate-environments/versions";
import { harnessJobKeys } from "src/api/simulate-environments/harnessJobKeys";
import BuilderConsole from "../../buildEnvironment/console/BuilderConsole";
import Iconify from "src/components/iconify";
import ShimmerText from "../../components/ShimmerText";
import useSourceAcceptedToast from "./useSourceAcceptedToast";
import { PROPOSALS_COPY as COPY } from "./proposals";
import SourceReviewPanel from "./SourceReviewPanel";
import {
  isKbFileMissing,
  KB_FILE_MISSING_COPY,
  overUploadLimit,
  uploadOff,
} from "./sources.constants";
import { BUILD_FILES_ACCEPT } from "../../buildDrawer/forms/shared/buildFiles";

/** @param {import("../../buildEnvironment/console/BuilderConsole").BuilderConsoleProps & { envId: string, onSend: (text: string) => void }} props */
export default function SourceBuilderConsole({
  envId,
  turns = [],
  onSend,
  ...props
}) {
  const upload = useUploadDesignDocument();
  const capabilities = useSourceCapabilities(envId);
  const off = uploadOff(capabilities.data);
  const create = useCreateSourceReview();
  const { reviewId, setReviewId } = useActiveEnvironmentSourceReview(envId);
  const { data: activeReview } = useEnvironmentSourceReview(reviewId);
  const filesInReview =
    activeReview?.scope?.id === envId
      ? activeReview.preview?.sources || []
      : [];
  const client = useQueryClient();
  const pending = useRef(null);
  const chat = useRef(null);
  const openKnowledge = useRef(null);
  // The review just sent from here, brought into view once its card has drawn.
  const showOnRead = useRef(null);
  const showCard = (id) => {
    if (showOnRead.current !== id) return;
    showOnRead.current = null;
    chat.current?.show(`sources-${id}`);
  };
  const [state, setState] = useState(null);

  const prepare = async () => {
    const batch = pending.current;
    if (!batch || batch.running) return;
    batch.running = true;
    setState({ busy: true, names: batch.names });
    try {
      const limit = overUploadLimit(batch.files, batch.basis.upload);
      if (limit) throw new Error(limit);
      for (const [index, file] of batch.files.entries()) {
        if (!batch.ids[index]) batch.ids[index] = (await upload(file)).id;
      }
      if (!batch.reviewId) {
        const review = await create.mutateAsync({
          scope: {
            kind: "environment",
            id: envId,
            environment_version_id: batch.basis.environment_version_id,
            expected_draft: batch.basis.draft,
          },
          document_ids: batch.ids,
          ...(batch.knowledge.length > 0 && {
            knowledge_base: batch.knowledge.map((item) => item.selection),
          }),
          document_purposes: Object.fromEntries(
            batch.files.flatMap((file, index) =>
              file.name.toLowerCase().endsWith(".pdf")
                ? [
                    [
                      batch.ids[index],
                      batch.policyFiles.includes(file) ? "policy" : "reference",
                    ],
                  ]
                : [],
            ),
          ),

          idempotency_key: batch.key,
        });
        batch.reviewId = review.id;
      }
      await sendHarnessConversationMessage(envId, {
        content: batch.text || "Review the attached files.",
        kind: "user_message",
        source_review_id: batch.reviewId,
        client_request_id: batch.key,
      });
      setReviewId(batch.reviewId);
      showOnRead.current = batch.reviewId;
      client.invalidateQueries({ queryKey: harnessJobKeys.detail(envId) });
      pending.current = null;
      setState(null);
    } catch (err) {
      batch.running = false;
      setState({
        error: isKbFileMissing(err)
          ? KB_FILE_MISSING_COPY.message(batch.knowledge, err)
          : err.detail || err.message || "Could not prepare these files.",
        kbFileMissing: isKbFileMissing(err),
        names: batch.names,
      });
    }
  };

  const send = (text, files = [], policyFiles = [], knowledge = []) => {
    if (!files.length && !knowledge.length) return onSend(text);
    if (pending.current || reviewId || !capabilities.data || off) return;
    pending.current = {
      text,
      files,
      knowledge,
      names: [
        ...files.map((f) => f.name),
        ...knowledge.map((item) => item.label),
      ],
      ids: [],
      policyFiles,
      key: harnessIdempotencyKey(),
      basis: capabilities.data,
    };
    prepare();
  };
  const close = () => setReviewId(null);
  const notifyAccepted = useSourceAcceptedToast();
  const refresh = (review, requestBody) => {
    notifyAccepted(review, requestBody);
    client.invalidateQueries({ queryKey: sourceSummaryKey(envId) });
    client.invalidateQueries({ queryKey: draftsKey(envId) });
  };
  const editor = (id) => (
    <Box
      component="section"
      aria-label={COPY.cardTitle}
      sx={{ border: 1, borderColor: "divider", borderRadius: 1 }}
    >
      <Box sx={{ px: 1.5, py: 1.25, borderBottom: 1, borderColor: "divider" }}>
        <Typography sx={{ typography: "m3", fontWeight: 600 }}>
          {COPY.cardTitle}
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {COPY.cardSubtitle}
        </Typography>
      </Box>
      <Box sx={{ px: 1.5, pb: 1.5 }}>
        <SourceReviewPanel
          inlineActions
          onShown={() => showCard(id)}
          reviewId={id}
          ownerId={envId}
          canEdit={capabilities.isSuccess}
          environmentBasis={capabilities.data}
          acceptLabel="Add to draft"
          onAccepted={refresh}
          onCancelled={close}
          onDismiss={close}
        />
      </Box>
    </Box>
  );
  const status = state ? (
    <Stack spacing={1}>
      <Typography variant="body2">
        Attached: {state.names.join(", ")}
      </Typography>
      {state.busy ? (
        <ChatFileRows names={state.names} reading />
      ) : (
        // Buttons under the text: beside it they squeeze the message in a
        // narrow chat column.
        <Alert severity="error">
          {state.error}
          <Stack direction="row" spacing={0.5} sx={{ mt: 0.5 }}>
            {state.kbFileMissing ? (
              <Button
                variant="outlined"
                size="small"
                onClick={() => {
                  pending.current = null;
                  setState(null);
                  openKnowledge.current?.();
                }}
              >
                {KB_FILE_MISSING_COPY.chooseAnother}
              </Button>
            ) : (
              <Button variant="outlined" size="small" onClick={prepare}>
                Retry
              </Button>
            )}
            <Button
              size="small"
              onClick={() => {
                pending.current = null;
                setState(null);
              }}
            >
              {KB_FILE_MISSING_COPY.dismiss}
            </Button>
          </Stack>
        </Alert>
      )}
    </Stack>
  ) : null;
  const history = turns.flatMap((turn) => {
    const id = turn.sourceReviewId;
    if (!id) return [turn];
    const node =
      reviewId === id ? (
        editor(id)
      ) : (
        <Button
          variant="outlined"
          disabled={Boolean(reviewId)}
          onClick={() => setReviewId(id)}
        >
          View attached source review
        </Button>
      );
    return [
      reviewId === id && filesInReview.length
        ? {
            ...turn,
            text: [
              turn.text,
              "Attached: " +
                filesInReview
                  .map((s) => s.filename || "Source file")
                  .join(", "),
            ]
              .filter(Boolean)
              .join(" · "),
          }
        : turn,
      {
        id: turn.id + "-sources",
        role: "builder",
        steps: [
          {
            id: "sources-" + id,
            kind: "node",
            node: (
              <Stack spacing={1}>
                {reviewId === id && filesInReview.length > 0 && (
                  <ChatFileRows
                    names={filesInReview.map(
                      (s) => s.filename || "Source file",
                    )}
                    reading={activeReview.state === "reading"}
                  />
                )}
                {node}
              </Stack>
            ),
          },
        ],
      },
    ];
  });
  if (status)
    history.push({
      id: "upload-status",
      role: "builder",
      steps: [{ id: "pending-files", kind: "node", node: status }],
    });
  return (
    <BuilderConsole
      {...props}
      canChooseFilePurpose
      sourceMenu={
        capabilities.data && {
          envId,
          limits: capabilities.data.upload && {
            ...capabilities.data.upload,
            formats: BUILD_FILES_ACCEPT.split(",").map((ext) => ext.slice(1)),
          },
          knowledgeBase: Boolean(capabilities.data.knowledge_base?.enabled),
          openRef: openKnowledge,
        }
      }
      canAttach={Boolean(capabilities.data && !reviewId && !state && !off)}
      attachHold={off || undefined}
      scrollRef={chat}
      onSend={send}
      turns={history}
    />
  );
}
SourceBuilderConsole.propTypes = {
  envId: PropTypes.string.isRequired,
  turns: PropTypes.array,
  onSend: PropTypes.func.isRequired,
};

function ChatFileRows({ names, reading }) {
  return (
    <Box
      component="section"
      aria-label="Attached files"
      sx={{ border: 1, borderColor: "divider", borderRadius: 1 }}
    >
      {names.map((name, index) => (
        <Stack
          key={index}
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 1.25,
            py: 1,
            "& + &": { borderTop: 1, borderColor: "divider" },
          }}
        >
          <Iconify icon="solar:file-text-linear" width={14} />
          <Typography
            variant="body2"
            sx={{ flex: 1, overflowWrap: "anywhere" }}
          >
            {name}
          </Typography>
          {reading ? (
            <ShimmerText>Reading…</ShimmerText>
          ) : (
            <Typography variant="caption" color="text.secondary">
              Read
            </Typography>
          )}
        </Stack>
      ))}
    </Box>
  );
}
ChatFileRows.propTypes = {
  names: PropTypes.arrayOf(PropTypes.string).isRequired,
  reading: PropTypes.bool,
};

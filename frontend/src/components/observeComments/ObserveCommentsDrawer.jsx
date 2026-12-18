import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Avatar,
  Box,
  Button,
  Divider,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import SideDrawer from "src/components/side-drawer";
import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import ConfirmDialog from "src/components/custom-dialog/confirm-dialog";
import { fToNow } from "src/utils/format-time";
import {
  observeCommentError,
  useDeleteObserveComment,
  useObserveComments,
  usePostObserveComment,
} from "src/api/project/observe-comments";
import ObserveCommentComposer from "./ObserveCommentComposer";
import { displayName, splitMentions } from "./mentions";

const TARGET_LABELS = {
  trace: "this trace",
  span: "this span",
  session: "this session",
};

const initial = (user) => displayName(user).trim().charAt(0).toUpperCase();

const CommentBody = ({ body, mentionedUsers }) => (
  <Typography
    typography="s1"
    color="text.primary"
    component="div"
    sx={{ whiteSpace: "pre-wrap", wordBreak: "break-word" }}
  >
    {splitMentions(body, mentionedUsers).map((part, i) =>
      part.type === "mention" ? (
        <Box
          key={i}
          component="span"
          data-testid="observe-comment-mention"
          sx={{ fontWeight: 500 }}
        >
          {part.value}
        </Box>
      ) : (
        <React.Fragment key={i}>{part.value}</React.Fragment>
      ),
    )}
  </Typography>
);

CommentBody.propTypes = {
  body: PropTypes.string,
  mentionedUsers: PropTypes.array,
};

const CommentItem = ({ comment, onDelete }) => (
  <Stack
    direction="row"
    spacing={1.25}
    data-testid="observe-comment"
    sx={{ py: 1.5 }}
  >
    <Avatar sx={{ width: 24, height: 24, typography: "s3" }}>
      {initial(comment.author)}
    </Avatar>
    <Box sx={{ flex: 1, minWidth: 0 }}>
      <Stack direction="row" alignItems="center" spacing={1}>
        <Typography typography="s1" fontWeight={500} noWrap>
          {displayName(comment.author)}
        </Typography>
        {comment.created_at && (
          <Typography typography="s3" color="text.secondary" noWrap>
            {fToNow(comment.created_at)}
          </Typography>
        )}
        <Box sx={{ flex: 1 }} />
        {comment.can_delete && (
          <Tooltip title="Delete comment" arrow>
            <IconButton
              size="small"
              aria-label="Delete comment"
              onClick={() => onDelete(comment)}
            >
              <Iconify icon="solar:trash-bin-trash-linear" width={16} />
            </IconButton>
          </Tooltip>
        )}
      </Stack>
      <CommentBody
        body={comment.body}
        mentionedUsers={comment.mentioned_users}
      />
    </Box>
  </Stack>
);

CommentItem.propTypes = {
  comment: PropTypes.object.isRequired,
  onDelete: PropTypes.func.isRequired,
};

/**
 * Side panel with the comment thread on a trace, span or session, oldest
 * first, and a composer with @mentions at the bottom.
 */
const ObserveCommentsDrawer = ({
  open,
  onClose,
  projectId,
  targetType,
  targetId,
}) => {
  const { data, isLoading, isError, refetch, isRefetching } =
    useObserveComments(projectId, targetType, targetId, { enabled: open });
  const post = usePostObserveComment(projectId, targetType, targetId);
  const remove = useDeleteObserveComment(projectId, targetType, targetId);
  const [toDelete, setToDelete] = useState(null);

  const comments = data?.comments ?? [];
  const where = TARGET_LABELS[targetType] ?? "this item";

  const handleSubmit = async (payload) => {
    try {
      await post.mutateAsync(payload);
    } catch (error) {
      enqueueSnackbar(observeCommentError(error, "Couldn't post the comment."), {
        variant: "error",
      });
      throw error;
    }
  };

  const confirmDelete = async () => {
    const comment = toDelete;
    if (!comment) return;
    try {
      await remove.mutateAsync(comment.id);
      enqueueSnackbar("Comment deleted", { variant: "success" });
      setToDelete(null);
    } catch (error) {
      enqueueSnackbar(
        observeCommentError(error, "Couldn't delete the comment."),
        { variant: "error" },
      );
    }
  };

  return (
    <SideDrawer
      anchor="right"
      open={Boolean(open)}
      onClose={onClose}
      // Keep keys pressed in this panel (or its confirm dialog) from reaching
      // document-level shortcuts of the drawer behind it (J/K/Esc in the
      // trace drawer header), which would swap the thread under the panel.
      onKeyDown={(e) => e.stopPropagation()}
      PaperProps={{
        "data-testid": "observe-comments-drawer",
        sx: { width: 420, maxWidth: "100vw", display: "flex" },
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        sx={{ px: 2, py: 1.5 }}
      >
        <Box sx={{ minWidth: 0 }}>
          <Typography typography="m1">Comments</Typography>
          <Typography typography="s3" color="text.secondary" noWrap>
            {`On ${where}`}
          </Typography>
        </Box>
        <IconButton size="small" aria-label="Close comments" onClick={onClose}>
          <Iconify icon="solar:close-linear" width={16} />
        </IconButton>
      </Stack>
      <Divider />
      <Box sx={{ flex: 1, overflowY: "auto", px: 2 }}>
        {isLoading ? (
          <ContentSkeleton variant="rows" rows={3} sx={{ py: 2 }} />
        ) : isError ? (
          <ErrorState
            title="Couldn't load comments"
            onRetry={() => refetch()}
            retrying={isRefetching}
          />
        ) : comments.length === 0 ? (
          <EmptyState
            variant="no-results"
            icon="solar:chat-round-line-linear"
            title="No comments yet"
            description={`Start a thread on ${where}. Type @ to mention a teammate.`}
          />
        ) : (
          <Stack divider={<Divider flexItem />}>
            {comments.map((comment) => (
              <CommentItem
                key={comment.id}
                comment={comment}
                onDelete={setToDelete}
              />
            ))}
          </Stack>
        )}
      </Box>
      <Divider />
      <Box sx={{ p: 2 }}>
        <ObserveCommentComposer
          onSubmit={handleSubmit}
          submitting={post.isPending}
        />
      </Box>
      <ConfirmDialog
        open={Boolean(toDelete)}
        onClose={() => setToDelete(null)}
        title="Delete comment?"
        content="The comment is removed from this thread."
        action={
          <Button
            variant="contained"
            color="error"
            onClick={confirmDelete}
            disabled={remove.isPending}
          >
            Delete
          </Button>
        }
      />
    </SideDrawer>
  );
};

ObserveCommentsDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
  projectId: PropTypes.string,
  targetType: PropTypes.oneOf(["span", "trace", "session"]).isRequired,
  targetId: PropTypes.string,
};

export default ObserveCommentsDrawer;

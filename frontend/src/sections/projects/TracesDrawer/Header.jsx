import { LoadingButton } from "@mui/lab";
import { Button, IconButton, Stack, Typography, Skeleton } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import PropTypes from "prop-types";
import React, { useState } from "react";
import { ShowComponent } from "src/components/show";
import SvgColor from "src/components/svg-color";
import { ShareDialog } from "src/components/share-dialog";
import ObserveCommentsButton from "src/components/observeComments/ObserveCommentsButton";

export default function Header({
  rowData,
  sessionName,
  onClose,
  hasNextTrace,
  hasPrevTrace,
  handleNextTrace,
  handlePrevTrace,
  isNextLoading,
  isPrevLoading,
  initialLoading,
  projectId,
  sessionId,
}) {
  const [shareOpen, setShareOpen] = useState(false);
  const isAnyLoading = isNextLoading || isPrevLoading || initialLoading;

  return (
    <Stack
      direction={"row"}
      justifyContent={"space-between"}
      alignItems={"flex-start"}
    >
      <Stack direction={"column"} gap={0}>
        <Typography
          typography="m3"
          fontWeight={"fontWeightSemiBold"}
          sx={{
            color: "text.primary",
          }}
        >
          Session
        </Typography>
        <Stack direction={"row"} alignItems={"center"} gap={1.5}>
          {isAnyLoading ? (
            <Skeleton variant="text" width={200} height={24} />
          ) : (
            <>
              {sessionName && sessionName !== rowData?.session_id && (
                <Typography
                  typography={"s2_1"}
                  fontWeight={"fontWeightMedium"}
                  color={"text.primary"}
                  sx={{ overflowWrap: "anywhere" }}
                >
                  {sessionName}
                </Typography>
              )}
              <Typography
                typography={"s2_1"}
                fontWeight={"fontWeightRegular"}
                color={"text.primary"}
              >
                {rowData?.session_id ? rowData?.session_id : "N/A"}
              </Typography>
              <ShowComponent condition={rowData?.session_id}>
                <IconButton
                  onClick={() => {
                    navigator.clipboard.writeText(rowData?.session_id);
                    enqueueSnackbar("Session Id copied");
                  }}
                  size="small"
                >
                  <SvgColor
                    src={"/assets/icons/ic_copy.svg"}
                    sx={{
                      bgcolor: "text.primary",
                      height: "14px",
                      width: "14px",
                    }}
                  />
                </IconButton>
              </ShowComponent>
            </>
          )}
        </Stack>
      </Stack>
      <Stack direction={"row"} alignItems={"center"} gap={1.5}>
        {projectId && sessionId && (
          <ObserveCommentsButton
            projectId={projectId}
            targetType="session"
            targetId={sessionId}
          />
        )}
        {sessionId && (
          <>
            <Button
              size="small"
              variant="outlined"
              onClick={() => setShareOpen(true)}
            >
              Share
            </Button>
            {shareOpen && (
              <ShareDialog
                open
                onClose={() => setShareOpen(false)}
                resourceType="session"
                resourceId={sessionId}
              />
            )}
          </>
        )}
        <LoadingButton
          loading={isPrevLoading}
          disabled={!hasPrevTrace || isNextLoading}
          onClick={handlePrevTrace}
          size="small"
          variant="outlined"
          startIcon={
            <SvgColor
              width="18px"
              sx={{
                bgcolor:
                  !hasPrevTrace || isNextLoading || isPrevLoading
                    ? "divider"
                    : "text.primary",
                rotate: "180deg",
              }}
              src={"/assets/icons/custom/lucide--chevron-right.svg"}
            />
          }
        >
          Prev
        </LoadingButton>
        <LoadingButton
          loading={isNextLoading}
          disabled={!hasNextTrace || isPrevLoading}
          onClick={handleNextTrace}
          size="small"
          variant="outlined"
          startIcon={
            <SvgColor
              width="18px"
              sx={{
                bgcolor:
                  !hasNextTrace || isPrevLoading || isNextLoading
                    ? "divider"
                    : "text.primary",
              }}
              src={"/assets/icons/custom/lucide--chevron-right.svg"}
            />
          }
        >
          Next
        </LoadingButton>
        <IconButton onClick={onClose}>
          <SvgColor
            src={"/assets/icons/ic_close.svg"}
            sx={{
              height: "22px",
              width: "22px",
              bgcolor: "text.primary",
            }}
          />
        </IconButton>
      </Stack>
    </Stack>
  );
}

Header.propTypes = {
  rowData: PropTypes.object,
  sessionName: PropTypes.string,
  onClose: PropTypes.func,
  hasNextTrace: PropTypes.bool,
  hasPrevTrace: PropTypes.bool,
  handleNextTrace: PropTypes.func,
  handlePrevTrace: PropTypes.func,
  isNextLoading: PropTypes.bool,
  isPrevLoading: PropTypes.bool,
  initialLoading: PropTypes.bool,
  projectId: PropTypes.string,
  sessionId: PropTypes.string,
};

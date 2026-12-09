// Folder upload: a webkitdirectory input sends a copy of a local folder to the
// isolated runner, leaving .env and generated dependency folders behind.
export const CODE_UPLOAD_COPY = {
  title: "Upload your agent folder",
  hint: "Send a copy of a local folder to the isolated runner. .env files and generated dependency folders are left behind.",
  choose: "Choose folder",
  replace: "Replace",
  uploaded: "Files",
  emptyHint: "Choose a folder to continue",
  uploadingHint: "Uploading your folder to the runner…",
  entryHelper: "The file that starts the agent. Leave it empty and we find it.",
  nameHelper: "Names the environment and its agent.",
  // Shown when the runner refuses an upload for having more files than it
  // accepts (the server's source_file_limit_exceeded code).
  tooManyFiles:
    "This folder has too many files for the runner to accept in one upload. Trim it to your agent's own source, or upload a smaller subfolder.",
};

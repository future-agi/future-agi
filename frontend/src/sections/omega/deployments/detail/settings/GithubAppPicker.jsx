import React, { useCallback, useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Autocomplete from "@mui/material/Autocomplete";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { useDeploymentsApi } from "../../api/DeploymentsApiContext";
import {
  NO_GITHUB_ACCOUNT,
  NO_GITHUB_APP,
  githubSourceProblem,
} from "../../lib/githubSource";
import { FeedbackBanners, isFeatureUnavailable } from "./SettingsPrimitives";

const NO_REPOS = { rows: [], next: null };

/**
 * Whether the server has no list of accounts at all. One that has it, but
 * cannot read it now, says so with a code of its own (github_unavailable).
 */
const hasNoAccountList = (err) =>
  isFeatureUnavailable(err) &&
  (err.status === 404 ||
    err.status === 501 ||
    err.code === "deployments_unavailable");

/**
 * An account that has the GitHub App, and one of its repositories. Nothing is
 * asked before this is shown: each list is a call to GitHub, and the server
 * allows only a few of them.
 */
export default function GithubAppPicker({ picked, onPick, disabled }) {
  const api = useDeploymentsApi();
  // Undefined while they are being read; null when they could not be read.
  const [accounts, setAccounts] = useState(undefined);
  const [hasApp, setHasApp] = useState(true);
  const [account, setAccount] = useState("");
  const [repos, setRepos] = useState(NO_REPOS);
  const [reading, setReading] = useState(false);
  const [error, setError] = useState("");
  // The answer about an account that is no longer chosen is not shown.
  const asked = useRef(0);

  const readAccounts = useCallback(async () => {
    asked.current += 1;
    const mine = asked.current;
    setAccounts(undefined);
    setError("");
    try {
      const answer = await api.listGithubInstallations();
      if (mine !== asked.current) return;
      setHasApp(answer.configured);
      setAccounts(answer.installations);
    } catch (err) {
      if (mine !== asked.current) return;
      if (hasNoAccountList(err)) {
        setHasApp(false);
        setAccounts([]);
        return;
      }
      setAccounts(null);
      setError(githubSourceProblem(err));
    }
  }, [api]);

  useEffect(() => {
    readAccounts();
    return () => {
      asked.current += 1;
    };
  }, [readAccounts]);

  const readRepos = async (id, cursor = null) => {
    asked.current += 1;
    const mine = asked.current;
    setReading(true);
    setError("");
    try {
      const page = await api.listGithubRepos(id, { cursor });
      if (mine !== asked.current) return;
      setRepos((before) => ({
        rows: cursor ? [...before.rows, ...page.repos] : page.repos,
        next: page.nextCursor,
      }));
    } catch (err) {
      if (mine === asked.current) setError(githubSourceProblem(err));
    } finally {
      if (mine === asked.current) setReading(false);
    }
  };

  const chooseAccount = (id) => {
    setAccount(id);
    setRepos(NO_REPOS);
    onPick(null);
    readRepos(id);
  };

  if (accounts === undefined)
    return (
      <Typography typography="s2" color="text.secondary" role="status">
        Reading the GitHub accounts…
      </Typography>
    );
  if (accounts === null)
    return (
      <FeedbackBanners
        error={error}
        onRefresh={readAccounts}
        testIdPrefix="github-app"
      />
    );
  if (accounts.length === 0)
    return (
      <Box>
        <Typography
          typography="s2"
          color="text.secondary"
          role="status"
          data-testid="github-app-none"
        >
          {hasApp ? NO_GITHUB_ACCOUNT : NO_GITHUB_APP}
        </Typography>
        {hasApp ? (
          <Button
            size="small"
            color="inherit"
            disabled={disabled}
            onClick={readAccounts}
            sx={{ mt: 0.5, ml: -0.5 }}
          >
            Look for accounts again
          </Button>
        ) : null}
      </Box>
    );
  const isEmpty = account && !reading && !error && repos.rows.length === 0;
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
      <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
        <TextField
          select
          size="small"
          label="GitHub account"
          value={account}
          onChange={(e) => chooseAccount(e.target.value)}
          disabled={disabled}
          sx={{ flex: "1 1 180px", minWidth: 0, maxWidth: 280 }}
          inputProps={{ "data-testid": "github-app-account" }}
        >
          {accounts.map(({ id, accountLogin }) => (
            <MenuItem key={id} value={id}>
              {accountLogin}
            </MenuItem>
          ))}
        </TextField>
        <Autocomplete
          size="small"
          options={repos.rows}
          value={picked}
          onChange={(_, repo) =>
            onPick(repo && { ...repo, installationId: account })
          }
          getOptionLabel={({ fullName }) => fullName}
          isOptionEqualToValue={(option, value) => option.id === value.id}
          disabled={disabled || !account}
          loading={reading}
          loadingText="Reading the repositories…"
          noOptionsText={
            repos.next ? "Not among those read so far" : "No such repository"
          }
          sx={{
            flex: "1 1 260px",
            minWidth: 0,
            maxWidth: 480,
            "& .MuiInputBase-root.MuiInputBase-sizeSmall": { py: "2px" },
          }}
          renderInput={(params) => (
            <TextField
              {...params}
              label="Repository"
              helperText={
                (!account && "Choose the account first.") ||
                (reading && "Reading the repositories…") ||
                (repos.next && "There are more than these.") ||
                undefined
              }
            />
          )}
        />
        {repos.next ? (
          <Button
            size="small"
            color="inherit"
            disabled={disabled || reading}
            onClick={() => readRepos(account, repos.next)}
            sx={{ alignSelf: "center" }}
          >
            Read more repositories
          </Button>
        ) : null}
      </Box>
      {isEmpty ? (
        <Typography typography="s2" color="text.secondary" role="status">
          The GitHub App may see no repository of this account. On GitHub, an
          owner of the account chooses which ones it may see.
        </Typography>
      ) : null}
      <FeedbackBanners
        error={error}
        onRefresh={() => readRepos(account, repos.next)}
        testIdPrefix="github-app"
      />
    </Box>
  );
}

GithubAppPicker.propTypes = {
  /** The chosen repository, with the account it was found under. */
  picked: PropTypes.object,
  onPick: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
};

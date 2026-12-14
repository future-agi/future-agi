# shellcheck shell=bash
# .env access for bin/install, bin/uninstall and bin/dev. Sourced, with the
# repository root as the working directory.
#
# .env is read the way Docker Compose reads it (compose-go's dotenv parser),
# so the installer and the containers see the same values:
# - A line assigns KEY when it is, after any whitespace and an optional
#   `export` with blanks after it, KEY, optional blanks, then `=`. A UTF-8 BOM
#   before the first line, and the CR of a CRLF line end, are not part of it.
#   The last such line wins.
# - The value starts after the blanks that follow `=`. There, and after
#   `export`, only Compose's isSpace is skipped (tab, VT, FF, CR, space, U+0085
#   and U+00A0): any other Unicode space, such as U+3000, starts the value.
# - An unquoted value runs to the end of the line, is cut at the first ` #`
#   (a space, then #; a tab before # starts no comment) and loses the
#   whitespace at its end, Unicode spaces such as U+3000 included.
# - A quoted value runs to the next quote of its kind not preceded by a
#   backslash: \' inside single quotes and \" inside double quotes are a quote
#   that does not end it. A value in single quotes is then the text between
#   them, \' giving ' and any other \x left as written; in double quotes,
#   \" \\ \$ \a \b \f \n \r \t \v are decoded, \0 and three octal digits up to
#   0377 give that code point, \0 and other digits lose the 0, and any other
#   \x stays as written.
# Not done here: `$VAR`/`${VAR}`/`$$` in unquoted and double-quoted values,
# which Compose interpolates, are returned as written by env_value
# (compose_env_interpolated resolves `$$` and refuses the rest); a quoted
# value that continues on the next line, or one never closed (Compose refuses
# that file), is read as an unquoted value of its first line; text after a
# closing quote is ignored; `KEY: value` and a bare `KEY` line assign nothing
# here.

# Compose's isSpace, which it skips after `export` and before a value: these
# blanks, then U+0085 and U+00A0 as UTF-8 bytes.
_ENV_IS_SPACE_BLANKS=$' \t\v\f\r'
_ENV_IS_SPACE=($'\xc2\x85' $'\xc2\xa0')
# Whitespace as Go's unicode.IsSpace (Compose's parser) defines it, the set
# bin/lib/env.ps1 lists too: the ASCII blanks, then U+0085, U+00A0, U+1680,
# U+2000-U+200A, U+2028, U+2029, U+202F, U+205F and U+3000 as UTF-8 bytes,
# matched as strings so the locale does not matter.
_ENV_BLANKS=$' \t\n\v\f\r'
_ENV_SPACES=(
  "${_ENV_IS_SPACE[@]}" $'\xe1\x9a\x80'
  $'\xe2\x80\x80' $'\xe2\x80\x81' $'\xe2\x80\x82' $'\xe2\x80\x83'
  $'\xe2\x80\x84' $'\xe2\x80\x85' $'\xe2\x80\x86' $'\xe2\x80\x87'
  $'\xe2\x80\x88' $'\xe2\x80\x89' $'\xe2\x80\x8a'
  $'\xe2\x80\xa8' $'\xe2\x80\xa9' $'\xe2\x80\xaf' $'\xe2\x81\x9f'
  $'\xe3\x80\x80'
)
# What may follow `export` (Go's \s).
_ENV_EXPORT_GAP=$' \t\f\r'
_ENV_BOM=$'\xef\xbb\xbf'
_ENV_CR=$'\r'
_ENV_LF=$'\n'

# Sets _ENV_TRIMMED to VALUE without the whitespace at its start (l) or end
# (r), or without Compose's isSpace at its start (s).
_env_trim() { # l|r|s VALUE
  local v="$2" before sp
  while :; do
    before="$v"
    case "$1" in
      l)
        v="${v#[$_ENV_BLANKS]}"
        for sp in "${_ENV_SPACES[@]}"; do v="${v#"$sp"}"; done ;;
      s)
        v="${v#[$_ENV_IS_SPACE_BLANKS]}"
        for sp in "${_ENV_IS_SPACE[@]}"; do v="${v#"$sp"}"; done ;;
      *)
        v="${v%[$_ENV_BLANKS]}"
        for sp in "${_ENV_SPACES[@]}"; do v="${v%"$sp"}"; done ;;
    esac
    if [[ "$v" == "$before" ]]; then break; fi
  done
  _ENV_TRIMMED="$v"
  return 0
}

# When LINE (BOM already removed) assigns a variable, sets _ENV_KEY to its
# name and _ENV_REST to the text after `=`. Returns 1 for blank lines,
# comments and other lines that assign nothing.
_env_split_line() { # LINE
  local line
  _env_trim l "$1"
  line="$_ENV_TRIMMED"
  if [[ "$line" == export[$_ENV_EXPORT_GAP]* ]]; then
    _env_trim s "${line#export}"
    line="$_ENV_TRIMMED"
  fi
  if [[ "$line" == \#* || "$line" != *=* ]]; then return 1; fi
  _env_trim r "${line%%=*}"
  _ENV_KEY="$_ENV_TRIMMED"
  _ENV_REST="${line#*=}"
  return 0
}

# Sets _ENV_CHAR to the code point CODE (below 256) in UTF-8. A NUL, which
# a shell string cannot hold, gives "".
_env_code_point() { # CODE
  local escapes
  if (( $1 < 128 )); then
    printf -v escapes '\\0%03o' "$1"
  else
    printf -v escapes '\\0%03o\\0%03o' $((0xc0 | ($1 >> 6))) $((0x80 | ($1 & 0x3f)))
  fi
  printf -v _ENV_CHAR '%b' "$escapes"
  return 0
}

# Sets _ENV_UNESCAPED to TEXT (inside double quotes) with Compose's escapes
# decoded. \$ gives DOLLAR, by default $: Compose turns it into $$, which
# interpolation reads as $.
_env_unescape() { # TEXT [DOLLAR]
  local s="$1" out="" c i=0 dollar='$' digits
  if (( $# > 1 )); then dollar="$2"; fi
  while (( i < ${#s} )); do
    c="${s:i:1}"
    if [[ "$c" == '\' ]] && (( i + 1 < ${#s} )); then
      c="${s:i+1:1}"
      i=$((i + 2))
      case "$c" in
        a) out+=$'\a' ;;
        b) out+=$'\b' ;;
        f) out+=$'\f' ;;
        n) out+=$'\n' ;;
        r) out+=$'\r' ;;
        t) out+=$'\t' ;;
        v) out+=$'\v' ;;
        \\) out+="$c" ;;
        \$) out+="$dollar" ;;
        0)
          # As compose-go's expandEscapes: \0 takes up to three digits; three
          # octal ones up to 0377 give that code point, else the 0 is dropped.
          digits=""
          while (( ${#digits} < 3 )) && [[ "${s:i:1}" == [0123456789] ]]; do
            digits+="${s:i:1}"
            i=$((i + 1))
          done
          if [[ "$digits" == [0123][01234567][01234567] ]]; then
            _env_code_point $((8#$digits))
            out+="$_ENV_CHAR"
          else
            out+="\\$digits"
          fi ;;
        *) out+="\\$c" ;;
      esac
    else
      out+="$c"
      i=$((i + 1))
    fi
  done
  _ENV_UNESCAPED="$out"
  return 0
}

# Sets _ENV_VALUE to RAW, the text after `=`, as Compose reads it, and
# _ENV_QUOTE to the quote it was in (empty when unquoted). In double quotes
# \$ gives DOLLAR, by default $.
_env_parse_value() { # RAW [DOLLAR]
  local v="${1%"$_ENV_CR"}" q c chars="" i=1 escaped=0 dollar='$'
  if (( $# > 1 )); then dollar="$2"; fi
  _env_trim s "$v"
  v="$_ENV_TRIMMED"
  q="${v:0:1}"
  if [[ "$q" == "'" || "$q" == '"' ]]; then
    while (( i < ${#v} )); do
      c="${v:i:1}"
      i=$((i + 1))
      if [[ "$c" != "$q" ]]; then
        # In either kind of quotes a backslash before the quote keeps it from
        # ending the value; any other pair is put back as written.
        if [[ "$c" == '\' ]] && (( escaped == 0 )); then
          escaped=1
          continue
        fi
        if (( escaped == 1 )); then
          escaped=0
          chars+='\'
        fi
        chars+="$c"
      elif (( escaped == 1 )); then
        escaped=0
        chars+="$c"
      else
        if [[ "$q" == '"' ]]; then
          _env_unescape "$chars" "$dollar"
          chars="$_ENV_UNESCAPED"
        fi
        _ENV_VALUE="$chars"
        _ENV_QUOTE="$q"
        return 0
      fi
    done
  fi
  # Unquoted, or a quote this line does not close: read as written.
  v="${v%%" #"*}"
  _env_trim r "$v"
  _ENV_VALUE="$_ENV_TRIMMED"
  _ENV_QUOTE=""
  return 0
}

# Sets _ENV_RAW to the text after `=` on the last line of .env that assigns
# VAR. Returns 1 when no line does.
_env_raw() { # VAR
  local line first=1 found=1
  _ENV_RAW=""
  if [[ -f .env && -r .env ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
      if (( first == 1 )); then
        first=0
        line="${line#"$_ENV_BOM"}"
      fi
      if [[ "$line" == *"$1"* ]] && _env_split_line "$line" && [[ "$_ENV_KEY" == "$1" ]]; then
        _ENV_RAW="$_ENV_REST"
        found=0
      fi
    done < .env
  fi
  return "$found"
}

# Value of VAR in .env (its last line), or DEFAULT when that is unset or empty.
env_value() { # VAR [DEFAULT]
  local value=""
  if _env_raw "$1"; then
    _env_parse_value "$_ENV_RAW"
    value="$_ENV_VALUE"
  fi
  printf '%s' "${value:-${2:-}}"
}

# Succeeds when VAR is set and exported, even empty: then Compose takes it
# over .env. A shell variable that is not exported never reaches Compose.
_env_exported() { # VAR
  local declared
  declared=$(declare -p "$1" 2>/dev/null || :)
  declared="${declared#declare -}"
  [[ "${declared%% *}" == *x* && -n "${!1+set}" ]]
}

# VAR as Compose resolves it: exported in the shell (even empty), else from
# .env; DEFAULT when that is empty.
compose_env_value() { # VAR [DEFAULT]
  local value
  if _env_exported "$1"; then
    value="${!1}"
  else
    value=$(env_value "$1")
  fi
  printf '%s' "${value:-${2:-}}"
}

# Sets _ENV_RESOLVED to TEXT after Compose's interpolation, when TEXT names
# no variable: each `$$` gives `$`. Returns 1 for any other `$`, which names
# a variable (`$NAME`, `${NAME}`) or is one Compose refuses.
_env_resolve_dollars() { # TEXT
  local s="$1" out="" rest d='$'
  while [[ "$s" == *"$d"* ]]; do
    out+="${s%%"$d"*}"
    rest="${s#*"$d"}"
    if [[ "$rest" != "$d"* ]]; then return 1; fi
    out+="$d"
    s="${rest#"$d"}"
  done
  _ENV_RESOLVED="$out$s"
  return 0
}

# Sets _ENV_RESOLVED to VAR's value in .env after Compose's interpolation, of
# which only `$$` (and \$ in double quotes), giving `$`, is done here;
# single-quoted values are taken as they are, and no line assigning VAR
# gives "". Returns 1 when the value holds any other `$`.
_env_interpolated() { # VAR
  _ENV_RESOLVED=""
  _env_raw "$1" || return 0
  # \$ becomes $$ here, as in Compose, so the step below reads it as $.
  _env_parse_value "$_ENV_RAW" '$$'
  if [[ "$_ENV_QUOTE" == "'" ]]; then
    _ENV_RESOLVED="$_ENV_VALUE"
    return 0
  fi
  _env_resolve_dollars "$_ENV_VALUE"
}

# Sets _ENV_RESOLVED to VAR as Compose hands it to a container: exported in
# the shell (even empty), else .env's value as _env_interpolated reads it.
# Return the value in a variable so trailing newlines are preserved.
compose_env_interpolated() { # VAR
  if _env_exported "$1"; then
    _ENV_RESOLVED="${!1}"
    return 0
  fi
  _env_interpolated "$1"
}

# The Compose project: the environment, then .env, then the compose files'
# `name:`. bin/install --new-instance writes futureagi-2, -3, ... to .env.
# Exported but empty, COMPOSE_PROJECT_NAME still wins over .env, and Compose
# then names the project after the compose files or the directory: with a
# name in .env, another project than the one .env records. That is refused,
# as bin/update refuses it: the reason goes to stderr (through the caller's
# die when it has one) and this exits 1, which stops a caller running
# PROJECT=$(compose_project_name) under set -e.
compose_project_name() {
  local recorded message
  if _env_exported COMPOSE_PROJECT_NAME && [[ -z "${COMPOSE_PROJECT_NAME:-}" ]]; then
    recorded=$(env_value COMPOSE_PROJECT_NAME)
    if [[ -n "$recorded" ]]; then
      message="COMPOSE_PROJECT_NAME is set but empty in your shell, so Docker Compose ignores .env's COMPOSE_PROJECT_NAME=${recorded} and names the project after the compose file or the directory: this would act on that project, not the one .env records. If this is an unrelated shell export, run 'unset COMPOSE_PROJECT_NAME' to use the name recorded in .env. If this checkout really belongs to that fallback project, write its name, non-empty, as COMPOSE_PROJECT_NAME in .env and unset the empty shell export."
      if declare -F die >/dev/null; then die "$message"; fi
      printf '%s\n' "$message" >&2
      exit 1
    fi
  fi
  compose_env_value COMPOSE_PROJECT_NAME futureagi
}

# Sets _ENV_FORMATTED to VALUE written so that env_value and Compose both read
# VALUE back from it:
# - as it is, when nothing in it means anything to Compose;
# - else in single quotes (only \' is read as anything but itself there),
#   when it holds no single quote, CR or LF and does not end in a backslash
#   (the closing quote would then read as an escaped one);
# - else in double quotes, with \ " $ LF CR written as \\ \" \$ \n \r.
# Quoting is needed for ` #`, a leading #, whitespace at either end, a quote,
# $, a backslash, CR or LF.
_env_format_value() { # VALUE
  local v="$1" c out="" i=0 special=0
  case "$v" in
    *" #"* | \#* | *\'* | *\"* | *\$* | *\\* | *"$_ENV_CR"* | *"$_ENV_LF"*) special=1 ;;
  esac
  if (( special == 0 )); then
    _env_trim l "$v"
    if [[ "$_ENV_TRIMMED" != "$v" ]]; then special=1; fi
    _env_trim r "$v"
    if [[ "$_ENV_TRIMMED" != "$v" ]]; then special=1; fi
  fi
  if (( special == 0 )); then
    _ENV_FORMATTED="$v"
    return 0
  fi
  case "$v" in
    *\'* | *"$_ENV_CR"* | *"$_ENV_LF"* | *\\) ;;
    *)
      _ENV_FORMATTED="'$v'"
      return 0 ;;
  esac
  while (( i < ${#v} )); do
    c="${v:i:1}"
    i=$((i + 1))
    case "$c" in
      \\ | \" | \$) out+="\\$c" ;;
      "$_ENV_LF") out+='\n' ;;
      "$_ENV_CR") out+='\r' ;;
      *) out+="$c" ;;
    esac
  done
  _ENV_FORMATTED="\"$out\""
  return 0
}

# Sets _ENV_WITH_ENTRY to .env with ENTRY (`VAR=...`) where its first line
# assigning VAR was, and no other line assigning VAR; ENTRY is appended when
# none does. A BOM before the first line is kept. Built with shell builtins
# only. Returns 1 when .env exists but cannot be read.
_env_with_entry() { # VAR ENTRY
  local line bom first=1 written=0 out=""
  _ENV_WITH_ENTRY=""
  if [[ -f .env ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
      bom=""
      if (( first == 1 )); then
        first=0
        if [[ "$line" == "$_ENV_BOM"* ]]; then
          bom="$_ENV_BOM"
          line="${line#"$_ENV_BOM"}"
        fi
      fi
      if [[ "$line" == *"$1"* ]] && _env_split_line "$line" && [[ "$_ENV_KEY" == "$1" ]]; then
        if (( written == 0 )); then
          out+="$bom$2$_ENV_LF"
          written=1
        fi
      else
        out+="$bom$line$_ENV_LF"
      fi
    done < .env || return 1
  fi
  if (( written == 0 )); then
    out+="$2$_ENV_LF"
  fi
  _ENV_WITH_ENTRY="$out"
  return 0
}

# Set VAR=VALUE in .env: one `VAR=` line replaces every line Compose would
# read VAR from (an indented or `export VAR=` line further down would
# otherwise win), or is appended. VALUE is written as _env_format_value gives
# it, so env_value and Compose read VALUE back exactly. A value holding CR or
# LF is no longer refused as more than one line: it is written in double
# quotes as \r and \n, so the entry stays on one line. The new content is
# built with shell builtins only, so VALUE never reaches another program's
# arguments, then written to a private (0600) temporary file next to .env and
# moved over .env in one step.
set_env_var() { # VAR VALUE
  # Local, so the new content (every value of .env) is not left in a global
  # once this returns.
  local var="$1" _ENV_FORMATTED="" _ENV_WITH_ENTRY=""
  if [[ ! "$var" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
    printf 'set_env_var: invalid variable name: %s\n' "$var" >&2
    return 1
  fi
  _env_format_value "$2"
  _env_with_entry "$var" "$var=$_ENV_FORMATTED" || return 1
  # Write and rename in a subshell with its own trap, so an interrupt between
  # mktemp and mv removes the temporary file (it holds every value) without
  # replacing the caller's traps.
  (
    tmp=""
    trap '[ -n "$tmp" ] && rm -f -- "$tmp"; exit 130' INT TERM HUP
    tmp=$(mktemp .env.tmp.XXXXXX) || exit 1
    if ! printf '%s' "$_ENV_WITH_ENTRY" > "$tmp"; then
      rm -f -- "$tmp"
      exit 1
    fi
    if ! mv -- "$tmp" .env; then
      rm -f -- "$tmp"
      exit 1
    fi
  ) || return 1
}

# .env, then each line of .env.example that starts with an upper-case letter
# and whose key no line of .env assigns (read as above, so an indented or
# `export KEY=` line counts).
env_with_example_keys() {
  local line first=1 seen="$_ENV_LF"
  if [[ -f .env ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
      printf '%s\n' "$line" || return 1
      if (( first == 1 )); then
        first=0
        line="${line#"$_ENV_BOM"}"
      fi
      if _env_split_line "$line"; then seen+="$_ENV_KEY$_ENV_LF"; fi
    done < .env
  fi
  while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ "$line" == [[:upper:]]* && "$seen" != *"$_ENV_LF${line%%=*}$_ENV_LF"* ]]; then
      printf '%s\n' "$line" || return 1
    fi
  done < .env.example
  return 0
}

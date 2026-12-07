# shellcheck shell=bash
# .env access for bin/install, bin/uninstall and bin/dev. Sourced, with the
# repository root as the working directory.
#
# .env is read the way Docker Compose reads it (compose-go's dotenv parser),
# so the installer and the containers see the same values:
# - A line assigns KEY when it is, after any blanks and an optional `export `,
#   KEY, optional blanks, then `=`. A UTF-8 BOM before the first line, and the
#   CR of a CRLF line end, are not part of it. The last such line wins.
# - An unquoted value runs to the end of the line, is cut at the first ` #`
#   (a space, then #; a tab before # starts no comment) and loses the
#   whitespace at both ends, Unicode spaces such as U+00A0 included.
# - A value in single quotes is the text between them; in double quotes,
#   \" \\ \$ \a \b \f \n \r \t \v are decoded and any other \x stays as written.
# Not done here: `$VAR`/`${VAR}`/`$$` in unquoted and double-quoted values,
# which Compose interpolates, are returned as written; a quoted value that
# continues on the next line, or one never closed (Compose refuses that
# file), is read as an unquoted value of its first line; text after a closing
# quote is ignored; `KEY: value` and a bare `KEY` line assign nothing here.

# Whitespace as Go's unicode.IsSpace (Compose's parser) defines it, the set
# bin/lib/env.ps1 lists too: the ASCII blanks, then U+0085, U+00A0, U+1680,
# U+2000-U+200A, U+2028, U+2029, U+202F, U+205F and U+3000 as UTF-8 bytes,
# matched as strings so the locale does not matter.
_ENV_BLANKS=$' \t\n\v\f\r'
_ENV_SPACES=(
  $'\xc2\x85' $'\xc2\xa0' $'\xe1\x9a\x80'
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

# Sets _ENV_TRIMMED to VALUE without the whitespace at its start (l) or end (r).
_env_trim() { # l|r VALUE
  local v="$2" before sp
  while :; do
    before="$v"
    if [[ "$1" == l ]]; then
      v="${v#[$_ENV_BLANKS]}"
      for sp in "${_ENV_SPACES[@]}"; do v="${v#"$sp"}"; done
    else
      v="${v%[$_ENV_BLANKS]}"
      for sp in "${_ENV_SPACES[@]}"; do v="${v%"$sp"}"; done
    fi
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
    _env_trim l "${line#export}"
    line="$_ENV_TRIMMED"
  fi
  if [[ "$line" == \#* || "$line" != *=* ]]; then return 1; fi
  _env_trim r "${line%%=*}"
  _ENV_KEY="$_ENV_TRIMMED"
  _ENV_REST="${line#*=}"
  return 0
}

# Sets _ENV_UNESCAPED to TEXT (inside double quotes) with Compose's escapes
# decoded. \$ gives $: Compose turns it into $$, which interpolation reads as $.
_env_unescape() { # TEXT
  local s="$1" out="" c i=0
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
        \\ | \$) out+="$c" ;;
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

# Sets _ENV_VALUE to RAW, the text after `=`, as Compose reads it.
_env_parse_value() { # RAW
  local v="${1%"$_ENV_CR"}" q c chars="" i=1 escaped=0
  _env_trim l "$v"
  v="$_ENV_TRIMMED"
  q="${v:0:1}"
  if [[ "$q" == "'" || "$q" == '"' ]]; then
    while (( i < ${#v} )); do
      c="${v:i:1}"
      i=$((i + 1))
      if [[ "$c" != "$q" ]]; then
        # Only double quotes take escapes; single quotes are literal.
        if [[ "$q" == '"' && "$c" == '\' ]] && (( escaped == 0 )); then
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
          _env_unescape "$chars"
          chars="$_ENV_UNESCAPED"
        fi
        _ENV_VALUE="$chars"
        return 0
      fi
    done
  fi
  # Unquoted, or a quote this line does not close: read as written.
  v="${v%%" #"*}"
  _env_trim r "$v"
  _ENV_VALUE="$_ENV_TRIMMED"
  return 0
}

# Value of VAR in .env (its last line), or DEFAULT when that is unset or empty.
env_value() { # VAR [DEFAULT]
  local line raw="" found=0 first=1 value=""
  if [[ -f .env && -r .env ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
      if (( first == 1 )); then
        first=0
        line="${line#"$_ENV_BOM"}"
      fi
      if [[ "$line" == *"$1"* ]] && _env_split_line "$line" && [[ "$_ENV_KEY" == "$1" ]]; then
        raw="$_ENV_REST"
        found=1
      fi
    done < .env
    if (( found == 1 )); then
      _env_parse_value "$raw"
      value="$_ENV_VALUE"
    fi
  fi
  printf '%s' "${value:-${2:-}}"
}

# VAR as Compose resolves it: exported in the shell, else from .env, else
# DEFAULT.
compose_env_value() { # VAR [DEFAULT]
  local value="${!1:-}"
  printf '%s' "${value:-$(env_value "$1" "${2:-}")}"
}

# The Compose project: the environment, then .env, then the compose files'
# `name:`. bin/install --new-instance writes futureagi-2, -3, ... to .env.
compose_project_name() {
  compose_env_value COMPOSE_PROJECT_NAME futureagi
}

# Sets _ENV_FORMATTED to VALUE written so that env_value and Compose both read
# VALUE back from it:
# - as it is, when nothing in it means anything to Compose;
# - else in single quotes (taken literally), when it holds no single quote, CR
#   or LF and does not end in a backslash (a reader that takes \' as an
#   escaped quote would not see the value end there);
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

# .env with ENTRY (`VAR=...`) where its first line assigning VAR was, and no
# other line assigning VAR; ENTRY is appended when none does.
_env_with_entry() { # VAR ENTRY
  local line bom first=1 written=0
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
          printf '%s%s\n' "$bom" "$2" || return 1
          written=1
        fi
      else
        printf '%s%s\n' "$bom" "$line" || return 1
      fi
    done < .env
  fi
  if (( written == 0 )); then
    printf '%s\n' "$2" || return 1
  fi
  return 0
}

# Set VAR=VALUE in .env: one `VAR=` line replaces every line Compose would
# read VAR from (an indented or `export VAR=` line further down would
# otherwise win), or is appended. The new .env is written to a temporary
# file, then renamed over the old one.
set_env_var() { # VAR VALUE
  local var="$1" tmp
  _env_format_value "$2"
  tmp=$(mktemp .env.tmp.XXXXXX)
  if ! _env_with_entry "$var" "$var=$_ENV_FORMATTED" > "$tmp"; then
    rm -f -- "$tmp"
    return 1
  fi
  mv -- "$tmp" .env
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

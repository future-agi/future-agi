# shellcheck shell=bash
# .env access for bin/install, bin/uninstall and bin/dev. Sourced, with the
# repository root as the working directory.
#
# .env is read the way Docker Compose reads it (compose-go's dotenv parser),
# so the installer and the containers see the same values:
# - A line assigns KEY when it is, after any whitespace and an optional
#   `export` with blanks after it, KEY, optional blanks, then `=` or `:`
#   (`KEY: value` assigns as `KEY=value` does). A UTF-8 BOM before the first
#   line, and the CR of a CRLF line end, are not part of it. The last such
#   line wins.
# - A quoted value continues on later lines up to the quote of its kind that
#   ends it (as below, a backslash takes the character after it), and those
#   lines assign nothing. When that quote is never closed (Compose refuses
#   such a file), each later line is read on its own.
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
# - After the closing quote of a value, Compose reads on: another assignment
#   may follow on the same line (`A="x" B=1` defines both), and a quote that
#   second one opens and does not close continues on the next lines. Only the
#   text after the closing quote is read that way; an unquoted value runs to
#   the end of its line.
# - A quoted value that continues on later lines is returned whole, lines
#   joined with LF. One never closed (Compose refuses that file) is read as an
#   unquoted value of its first line.
# Not done here: `$VAR`/`${VAR}`/`$$` in unquoted and double-quoted values,
# which Compose interpolates, are returned as written by env_value
# (compose_env_interpolated resolves `$$` and refuses the rest); a bare `KEY`
# line assigns nothing here. set_env_var replaces only the assignment of the
# key it sets, keeps the rest of its line, and refuses to replace a value
# that continues on another line.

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
# name and _ENV_REST to the text after the first `=` or `:`, where Compose
# ends the name. Returns 1 for blank lines, comments and other lines that
# assign nothing.
_env_split_line() { # LINE
  local line head
  _env_trim l "$1"
  line="$_ENV_TRIMMED"
  if [[ "$line" == export[$_ENV_EXPORT_GAP]* ]]; then
    _env_trim s "${line#export}"
    line="$_ENV_TRIMMED"
  fi
  head="${line%%[=:]*}"
  if [[ "$line" == \#* || "$head" == "$line" ]]; then return 1; fi
  _env_trim r "$head"
  _ENV_KEY="$_ENV_TRIMMED"
  _ENV_REST="${line:${#head}+1}"
  return 0
}

# Succeeds when TEXT, inside a quoted value, holds the QUOTE that ends it, as
# _env_parse_value and Compose find it: a backslash takes the character
# after it, so neither a quote nor a backslash right after one ends it. Sets
# _ENV_CLOSE_AT to the number of characters of TEXT up to and including that
# QUOTE.
_env_close_offset() { # QUOTE TEXT
  local quote="$1" rest="$2" slash='\' before_quote before_slash used=0 step
  _ENV_CLOSE_AT=0
  while :; do
    before_quote="${rest%%"$quote"*}"
    if [[ "$before_quote" == "$rest" ]]; then return 1; fi
    before_slash="${rest%%"$slash"*}"
    if (( ${#before_slash} >= ${#before_quote} )); then
      _ENV_CLOSE_AT=$(( used + ${#before_quote} + 1 ))
      return 0
    fi
    step=$(( ${#before_slash} + 2 ))
    used=$(( used + step ))
    rest="${rest:step}"
  done
}

# Reads the assignments Compose takes from LINE (a BOM already removed): after
# a quoted value that closes on the line, whatever follows is read as the next
# assignment (`A="x" B=1` defines both). Sets, one entry per assignment in
# order:
#   _ENV_STMT_KEYS   its key
#   _ENV_STMT_BEGIN  the offset in LINE where its text starts (`export` too)
#   _ENV_STMT_END    the offset just past its value
#   _ENV_STMT_RAW    the text after its `=` or `:`, up to that end
# and _ENV_LINE_QUOTE to the quote the last assignment leaves open at the end
# of LINE (empty when none): its value continues on the next lines. An
# unquoted value, or a quote the line does not close, runs to the end of the
# line. Text that is no assignment ends the scan; _ENV_LINE_TRAIL is then 1
# when that text follows a value the line closed and is not a comment, text
# Compose cannot read (`A="x" BAD KEY="`).
_env_scan_line() { # LINE
  local line="$1" pos=0 rest begin start end value quote key closed lead
  _ENV_STMT_KEYS=() _ENV_STMT_BEGIN=() _ENV_STMT_END=() _ENV_STMT_RAW=()
  _ENV_LINE_QUOTE=""
  _ENV_LINE_TRAIL=0
  while :; do
    rest="${line:pos}"
    _env_trim l "$rest"
    if [[ -z "$_ENV_TRIMMED" ]]; then break; fi
    lead="$_ENV_TRIMMED"
    begin=$(( pos + ${#rest} - ${#_ENV_TRIMMED} ))
    if ! _env_split_line "$rest"; then
      if (( ${#_ENV_STMT_KEYS[@]} > 0 )) && [[ "$lead" != \#* ]]; then _ENV_LINE_TRAIL=1; fi
      break
    fi
    key="$_ENV_KEY"
    # Compose rejects a key with a space in it; so does this, after the first
    # assignment of a line.
    if (( ${#_ENV_STMT_KEYS[@]} > 0 )) && [[ "$key" == *" "* ]]; then
      _ENV_LINE_TRAIL=1
      break
    fi
    start=$(( ${#line} - ${#_ENV_REST} ))
    _env_trim s "$_ENV_REST"
    value="$_ENV_TRIMMED"
    end=${#line}
    closed=0
    quote="${value:0:1}"
    if [[ "$quote" == "'" || "$quote" == '"' ]]; then
      if _env_close_offset "$quote" "${value:1}"; then
        end=$(( ${#line} - ${#value} + 1 + _ENV_CLOSE_AT ))
        closed=1
      else
        _ENV_LINE_QUOTE="$quote"
      fi
    fi
    _ENV_STMT_KEYS+=("$key")
    _ENV_STMT_BEGIN+=("$begin")
    _ENV_STMT_END+=("$end")
    _ENV_STMT_RAW+=("${line:start:end-start}")
    if (( closed == 0 )); then break; fi
    pos=$end
  done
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

# Sets _ENV_RAW to the text after `=` of the last assignment of VAR in .env,
# through the quote that closes it when it is quoted, with the lines a quoted
# value continues on joined by LF. Returns 1 when none assigns VAR. Lines
# inside a quoted value that continues from an earlier line assign nothing,
# and the text after the quote that closes it is read as assignments again;
# when that quote is never closed, VAR's value is its first line, or the last
# of the later lines assigning it (HELD).
_env_raw() { # VAR
  local line first=1 found=1 quote="" held="" holding=1 acc="" accumulating=0 i last
  _ENV_RAW=""
  if [[ -f .env && -r .env ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
      if (( first == 1 )); then
        first=0
        line="${line#"$_ENV_BOM"}"
      fi
      if [[ -n "$quote" ]]; then
        if _env_close_offset "$quote" "$line"; then
          if (( accumulating == 1 )); then
            _ENV_RAW="$acc$_ENV_LF${line:0:_ENV_CLOSE_AT}"
            accumulating=0
          fi
          line="${line:_ENV_CLOSE_AT}"
          quote="" held="" holding=1
        else
          if (( accumulating == 1 )); then acc+="$_ENV_LF${line%"$_ENV_CR"}"; fi
          if [[ "$line" == *"$1"* ]] && _env_split_line "$line" && [[ "$_ENV_KEY" == "$1" ]]; then
            held="$_ENV_REST" holding=0
          fi
          continue
        fi
      fi
      if [[ "$line" == *"$1"* || "$line" == *\"* || "$line" == *\'* ]]; then
        _env_scan_line "$line"
        last=$(( ${#_ENV_STMT_KEYS[@]} - 1 ))
        i=0
        while (( i <= last )); do
          if [[ "${_ENV_STMT_KEYS[i]}" == "$1" ]]; then
            _ENV_RAW="${_ENV_STMT_RAW[i]}"
            found=0
            accumulating=0
          fi
          i=$(( i + 1 ))
        done
        if [[ -n "$_ENV_LINE_QUOTE" ]]; then
          quote="$_ENV_LINE_QUOTE"
          if (( last >= 0 )) && [[ "${_ENV_STMT_KEYS[last]}" == "$1" ]]; then
            accumulating=1
            acc="${_ENV_STMT_RAW[last]%"$_ENV_CR"}"
          fi
        fi
      fi
    done < .env
  fi
  if [[ -n "$quote" ]] && (( holding == 0 )); then
    _ENV_RAW="$held"
    found=0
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

# Sets _ENV_WITH_ENTRY to .env with ENTRY (`VAR=...`) where the first
# assignment of VAR was, and no other assignment of VAR; ENTRY is appended
# when none exists. Only the assignment is replaced: what else the line holds
# (`A="x" VAR=1 B=2` has three assignments) stays, and ENTRY is then written
# in quotes, so that Compose ends its value where the rest of the line starts.
# A line left with nothing is dropped. Lines inside a quoted value that
# continues from an earlier line are part of that value and kept as they are,
# apart from what follows the quote that closes it. A BOM before the first line
# is kept. Built with shell builtins only. Returns 1 when .env exists but
# cannot be read, 3 when a quoted value is never closed (VAR's own, any other,
# or one a later assignment on a line opens, whether or not VAR's value
# continues on another line), 4 when a line that assigns VAR has, after a value
# it closes, text that is neither an assignment nor a comment (Compose cannot
# read it, and rewriting the line would keep or drop it blindly), and else 2
# when VAR's value continues on another line, the order Set-EnvValue in
# bin/lib/env.ps1 checks them in. With 3 or 4, _ENV_SPANS holds the number of
# the line (for 3, the one that value starts on), never its key, which a
# malformed line can take from a value.
_env_with_entry() { # VAR ENTRY
  local line bom first=1 written=0 out="" quote="" n=0 spans=0 bad=0
  local prefix i last cursor begin end rebuilt matched suffix entry value
  _ENV_WITH_ENTRY=""
  _ENV_SPANS=""
  if [[ -f .env ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
      n=$((n + 1))
      bom=""
      if (( first == 1 )); then
        first=0
        if [[ "$line" == "$_ENV_BOM"* ]]; then
          bom="$_ENV_BOM"
          line="${line#"$_ENV_BOM"}"
        fi
      fi
      # The text of a closing line up to and including its closing quote is
      # kept as it is; what follows is read as assignments again.
      prefix=""
      if [[ -n "$quote" ]]; then
        if _env_close_offset "$quote" "$line"; then
          quote=""
          prefix="${line:0:_ENV_CLOSE_AT}"
          line="${line:_ENV_CLOSE_AT}"
        else
          out+="$line$_ENV_LF"
          continue
        fi
      fi
      matched=0
      if [[ "$line" == *"$1"* || "$line" == *\"* || "$line" == *\'* ]]; then
        _env_scan_line "$line"
        last=$(( ${#_ENV_STMT_KEYS[@]} - 1 ))
        if [[ -n "$_ENV_LINE_QUOTE" ]]; then
          quote="$_ENV_LINE_QUOTE"
          _ENV_SPANS="$n"
          if (( last >= 0 )) && [[ "${_ENV_STMT_KEYS[last]}" == "$1" ]]; then spans=1; fi
        fi
        cursor=0 rebuilt="" i=0
        while (( i <= last )); do
          if [[ "${_ENV_STMT_KEYS[i]}" == "$1" ]]; then
            matched=1
            begin="${_ENV_STMT_BEGIN[i]}"
            end="${_ENV_STMT_END[i]}"
            # Indentation before a line's first assignment is not kept.
            if (( i > 0 )) || [[ -n "$prefix" ]]; then
              rebuilt+="${line:cursor:begin-cursor}"
            fi
            if (( written == 0 )); then
              entry="$2"
              suffix="${line:end}"
              _env_trim l "$suffix"
              if [[ -n "$_ENV_TRIMMED" ]]; then
                value="${2#"$1="}"
                case "${value:0:1}" in
                  "'" | '"') ;;
                  *) entry="$1='$value'" ;;
                esac
              fi
              rebuilt+="$entry"
              written=1
            fi
            cursor=$end
          fi
          i=$(( i + 1 ))
        done
        if (( matched == 1 )); then
          rebuilt+="${line:cursor}"
          if (( _ENV_LINE_TRAIL == 1 && bad == 0 )); then bad=$n; fi
        fi
      fi
      if (( matched == 1 )); then
        _env_trim l "$rebuilt"
        if [[ -z "$_ENV_TRIMMED" && -z "$prefix" ]]; then continue; fi
        out+="$bom$prefix$rebuilt$_ENV_LF"
      else
        out+="$bom$prefix$line$_ENV_LF"
      fi
    done < .env || return 1
  fi
  if [[ -n "$quote" ]]; then return 3; fi
  if (( bad > 0 )); then
    _ENV_SPANS="$bad"
    return 4
  fi
  _ENV_SPANS=""
  if [[ "$spans" == 1 ]]; then return 2; fi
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
# moved over .env in one step. A VAR whose quoted value in .env continues on
# another line, or a .env with a quoted value that is never closed, is
# refused with .env unchanged: the message names the number of the line where
# a quoted value that is never closed starts when there is one, else VAR;
# never a value.
set_env_var() { # VAR VALUE
  # Local, so the new content (every value of .env) is not left in a global
  # once this returns.
  local var="$1" _ENV_FORMATTED="" _ENV_WITH_ENTRY="" _ENV_SPANS="" status=0
  if [[ ! "$var" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
    printf 'set_env_var: invalid variable name: %s\n' "$var" >&2
    return 1
  fi
  _env_format_value "$2"
  _env_with_entry "$var" "$var=$_ENV_FORMATTED" || status=$?
  if (( status != 0 )); then
    _env_say_refusal "$var" "$status"
    return 1
  fi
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

# Says, on stderr, that the quoted value starting on line LINE of .env is
# never closed. The line's number, not the text before its `=` or `:`, which
# on a malformed line can be part of a value.
_env_unclosed_quote_message() { # LINE
  printf 'The quoted value that starts on line %s of .env is never closed, so Docker Compose cannot read .env; close it by hand (.env unchanged)\n' "$1" >&2
}

# Says, on stderr, why _env_with_entry returned STATUS for VAR (_ENV_SPANS as
# it left it): nothing for a .env that cannot be read.
_env_say_refusal() { # VAR STATUS
  if (( $2 == 2 )); then
    printf '%s in .env spans more than one line; edit it by hand (.env unchanged)\n' "$1" >&2
  elif (( $2 == 3 )); then
    _env_unclosed_quote_message "$_ENV_SPANS"
  elif (( $2 == 4 )); then
    printf '%s is on line %s of .env, which has text after a quoted value that is not an assignment, so Docker Compose cannot read .env; fix that line by hand (.env unchanged)\n' "$1" "$_ENV_SPANS" >&2
  fi
  return 0
}

# Succeeds when set_env_var VAR would write; else says why on stderr, as
# set_env_var does, and returns 1. Writes nothing, so a caller can check
# before it changes .env in another way.
env_can_set_var() { # VAR
  local var="$1" _ENV_WITH_ENTRY="" _ENV_SPANS="" status=0
  if [[ ! "$var" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
    printf 'set_env_var: invalid variable name: %s\n' "$var" >&2
    return 1
  fi
  _env_with_entry "$var" "$var=x" || status=$?
  if (( status != 0 )); then
    _env_say_refusal "$var" "$status"
    return 1
  fi
  return 0
}

# .env, then each line of .env.example that starts with an upper-case letter
# and whose key no line of .env assigns (read as above, so an indented,
# `export KEY=` or `KEY: value` line counts, and a line inside a quoted value
# that continues across lines does not). Returns 1 after saying so when a
# quoted value in .env is never closed (including one that an assignment
# after a closing quote on a line opens): a line added after it would be part
# of that value. Also returns 1 when .env or .env.example cannot be opened, so
# an unreadable .env is never taken for an empty one. Sets ENV_EXAMPLE_ADDED to
# the number of lines it added.
env_with_example_keys() {
  local line first=1 seen="$_ENV_LF" quote="" opener="" n=0 i count
  ENV_EXAMPLE_ADDED=0
  if [[ -f .env && ! -r .env ]]; then
    printf 'Could not read .env (check its permissions); it was left unchanged\n' >&2
    return 1
  fi
  if [[ -f .env ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
      n=$((n + 1))
      printf '%s\n' "$line" || return 1
      if (( first == 1 )); then
        first=0
        line="${line#"$_ENV_BOM"}"
      fi
      if [[ -n "$quote" ]]; then
        if _env_close_offset "$quote" "$line"; then
          quote=""
          line="${line:_ENV_CLOSE_AT}"
        else
          continue
        fi
      fi
      _env_scan_line "$line"
      count=${#_ENV_STMT_KEYS[@]}
      i=0
      while (( i < count )); do
        seen+="${_ENV_STMT_KEYS[i]}$_ENV_LF"
        i=$(( i + 1 ))
      done
      if [[ -n "$_ENV_LINE_QUOTE" ]]; then
        quote="$_ENV_LINE_QUOTE"
        opener="$n"
      fi
    done < .env || return 1
  fi
  if [[ -n "$quote" ]]; then
    _env_unclosed_quote_message "$opener"
    return 1
  fi
  while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ "$line" == [[:upper:]]* && "$seen" != *"$_ENV_LF${line%%=*}$_ENV_LF"* ]]; then
      printf '%s\n' "$line" || return 1
      ENV_EXAMPLE_ADDED=$((ENV_EXAMPLE_ADDED + 1))
    fi
  done < .env.example || return 1
  return 0
}

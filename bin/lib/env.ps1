# .env access for bin/install.ps1, which dot-sources this file from the
# repository root.
#
# .env is read the way Docker Compose reads it, as bin/lib/env.sh describes
# (the same rules and the same limits): an optional `export ` and blanks
# around the key, the key ending at the first `=` or `:`, only Compose's
# isSpace (tab, VT, FF, CR, space, U+0085, U+00A0) skipped after `export` and
# before a value, ` #` comments on unquoted values, whitespace at the end of
# an unquoted value trimmed (Unicode spaces included), a backslash-escaped
# quote not ending a quoted value, single quotes otherwise literal, Compose's
# escapes (\0 octal ones too) decoded in double quotes, the lines a quoted
# value continues on assigning nothing, the last line wins. After the closing
# quote of a value another assignment may follow on the same line (`A="x" B=1`
# defines both), and a quote that one opens and does not close continues on
# the next lines. A quoted value that continues on later lines is returned
# whole, lines joined with LF. Get-EnvValue never expands `$`;
# Get-ComposeEnvInterpolated resolves `$$` and refuses the rest. ReadAllLines
# drops a UTF-8 BOM and the CR of CRLF line ends.

# Read/write .env as UTF-8 no BOM. PS 5.1's default Set-Content writes a
# UTF-8 BOM that some env-file readers choke on. The path is anchored to the
# PowerShell location: .NET resolves a relative one against the process
# directory, which Set-Location does not change.
function Read-EnvLines {
  if (Test-Path '.env') {
    [System.IO.File]::ReadAllLines((Join-Path (Get-Location) '.env'))
  } else {
    @()
  }
}
# Keep .env readable and writable only by the installing user on Unix/macOS
# (0600) and on Windows (owner, SYSTEM, and Administrators ACL with inherited
# access rules disabled).
function Test-EnvUnixHost {
  return ([System.Environment]::OSVersion.Platform -eq [System.PlatformID]::Unix)
}
function Set-EnvPathPrivateWindows {
  param([string]$Path)
  $acl = [System.Security.AccessControl.FileSecurity]::new()
  $acl.SetAccessRuleProtection($true, $false)
  $rights = [System.Security.AccessControl.FileSystemRights]::FullControl
  $allow = [System.Security.AccessControl.AccessControlType]::Allow
  $identities = @(
    [System.Security.Principal.WindowsIdentity]::GetCurrent().User,
    [System.Security.Principal.SecurityIdentifier]::new(
      [System.Security.Principal.WellKnownSidType]::LocalSystemSid,
      $null
    ),
    [System.Security.Principal.SecurityIdentifier]::new(
      [System.Security.Principal.WellKnownSidType]::BuiltinAdministratorsSid,
      $null
    )
  )
  foreach ($sid in $identities) {
    if ($null -eq $sid) { continue }
    $rule = [System.Security.AccessControl.FileSystemAccessRule]::new(
      $sid, $rights, $allow
    )
    $acl.AddAccessRule($rule)
  }
  Set-Acl -LiteralPath $Path -AclObject $acl
}
function Set-EnvPathPrivate {
  param([string]$Path)
  if (-not (Test-EnvUnixHost)) {
    Set-EnvPathPrivateWindows $Path
    return
  }
  $modeType = 'System.IO.UnixFileMode' -as [type]
  $method = if ($null -ne $modeType) {
    [System.IO.File].GetMethod('SetUnixFileMode', [Type[]]@([string], $modeType))
  } else {
    $null
  }
  if ($null -ne $method) {
    $mode = [Enum]::Parse($modeType, 'UserRead, UserWrite')
    [void]$method.Invoke($null, @($Path, $mode))
  } else {
    & chmod 600 -- $Path
    if ($LASTEXITCODE -ne 0) { throw "chmod failed on $Path" }
  }
}
# Restricts an existing .env in place without rewriting its contents. A
# symlinked or junctioned .env is replaced by a restricted copy of what it
# points at rather than modified through the link.
function Protect-EnvFile {
  $path = Join-Path (Get-Location) '.env'
  $item = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
  if ($null -eq $item) { return }
  $isReparse = (
    ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0
  )
  if ($null -ne $item.LinkType -or $isReparse) {
    Write-EnvLines @(Read-EnvLines)
  } else {
    Set-EnvPathPrivate $path
  }
}
function Write-EnvLines {
  param([string[]]$Lines)
  $utf8 = [System.Text.UTF8Encoding]::new($false)
  $path = Join-Path (Get-Location) '.env'
  # Create a temp file in the same directory and restrict its permissions
  # before writing any values, then move it over .env (a symlink or reparse
  # point is replaced, not followed).
  $tmp = Join-Path (Get-Location) ('.env.tmp.' + [guid]::NewGuid().ToString('N'))
  try {
    [System.IO.File]::Open(
      $tmp,
      [System.IO.FileMode]::CreateNew,
      [System.IO.FileAccess]::Write
    ).Dispose()
    Set-EnvPathPrivate $tmp
    [System.IO.File]::WriteAllLines($tmp, [string[]]$Lines, $utf8)
    Move-Item -LiteralPath $tmp -Destination $path -Force
  } finally {
    if (Test-Path -LiteralPath $tmp) {
      Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
    }
  }
}

# Whitespace as Go's unicode.IsSpace (Compose's parser) defines it, the set
# bin/lib/env.sh trims: listed rather than left to Char.IsWhiteSpace, so every
# PowerShell version trims exactly these.
function Get-EnvSpaceChars {
  $codes = @(0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x20, 0x85, 0xA0, 0x1680) + @(0x2000..0x200A) +
    @(0x2028, 0x2029, 0x202F, 0x205F, 0x3000)
  return , [char[]]$codes
}

# Compose's isSpace, which it skips after `export` and before a value: these
# blanks, U+0085 and U+00A0, but no other Unicode space.
function Get-EnvIsSpaceChars {
  $codes = @(0x09, 0x0B, 0x0C, 0x0D, 0x20, 0x85, 0xA0)
  return , [char[]]$codes
}

# The key a .env line assigns and the text after the first `=` or `:`, where
# Compose ends the key (Key, Rest), or $null for blank lines, comments and
# other lines that assign nothing.
function Split-EnvLine {
  param([string]$Line)
  $spaces = Get-EnvSpaceChars
  $isSpace = Get-EnvIsSpaceChars
  $text = $Line.TrimStart($spaces)
  if ($text -cmatch '^export[ \t\f\r]') { $text = $text.Substring(6).TrimStart($isSpace) }
  $eq = $text.IndexOfAny([char[]]@([char]'=', [char]':'))
  if ($text.StartsWith('#', [StringComparison]::Ordinal) -or $eq -lt 0) { return $null }
  [pscustomobject]@{ Key = $text.Substring(0, $eq).TrimEnd($spaces); Rest = $text.Substring($eq + 1) }
}

# Where, in Text inside a quoted value, the Quote that ends it is, as
# ConvertFrom-EnvRawValue and Compose find it: a backslash takes the
# character after it, so neither a quote nor a backslash right after one
# ends it. -1 when Text holds none.
function Get-EnvQuoteClose {
  param([char]$Quote, [string]$Text)
  $stops = [char[]]@($Quote, [char]'\')
  $at = $Text.IndexOfAny($stops)
  while ($at -ge 0) {
    if ($Text[$at] -ceq $Quote) { return $at }
    if ($at + 2 -ge $Text.Length) { return -1 }
    $at = $Text.IndexOfAny($stops, $at + 2)
  }
  return -1
}

# Whether Text, inside a quoted value, holds the Quote that ends it.
function Test-EnvQuoteCloses {
  param([char]$Quote, [string]$Text)
  return ((Get-EnvQuoteClose $Quote $Text) -ge 0)
}

# The assignments Compose takes from Line: after a quoted value that closes on
# the line, whatever follows is read as the next assignment (`A="x" B=1`
# defines both). Statements, in order, each with Key, Begin (where its text
# starts in Line, `export` included), End (just past its value) and Raw (the
# text after its `=` or `:`, up to End); and Open, the quote the last one
# leaves open at the end of Line (its value continues on the next lines), else
# $null. An unquoted value, or a quote the line does not close, runs to the
# end of the line. Text that is no assignment ends the scan; Trailing is then
# true when that text follows a value the line closed and is not a comment,
# text Compose cannot read (`A="x" BAD KEY="`).
function Get-EnvLineStatements {
  param([string]$Line)
  $spaces = Get-EnvSpaceChars
  $isSpace = Get-EnvIsSpaceChars
  $statements = [System.Collections.Generic.List[object]]::new()
  $open = $null
  $trailing = $false
  $pos = 0
  while ($pos -lt $Line.Length) {
    $tail = $Line.Substring($pos)
    $assignment = Split-EnvLine $tail
    if ($null -eq $assignment) {
      $lead = $tail.TrimStart($spaces)
      if ($statements.Count -gt 0 -and $lead.Length -gt 0 -and
          -not $lead.StartsWith('#', [StringComparison]::Ordinal)) {
        $trailing = $true
      }
      break
    }
    # Compose rejects a key with a space in it; so does this, after the first
    # assignment of a line.
    if ($statements.Count -gt 0 -and $assignment.Key.IndexOf([char]' ') -ge 0) {
      $trailing = $true
      break
    }
    $begin = $pos + $tail.Length - $tail.TrimStart($spaces).Length
    $restStart = $Line.Length - $assignment.Rest.Length
    $value = $assignment.Rest.TrimStart($isSpace)
    $valueStart = $Line.Length - $value.Length
    $end = $Line.Length
    $closed = $false
    if ($value.Length -gt 0 -and ($value[0] -ceq [char]"'" -or $value[0] -ceq [char]'"')) {
      $quote = $value[0]
      $close = Get-EnvQuoteClose $quote $value.Substring(1)
      if ($close -ge 0) {
        $end = $valueStart + 1 + $close + 1
        $closed = $true
      } else {
        $open = $quote
      }
    }
    $statements.Add([pscustomobject]@{
      Key = $assignment.Key; Begin = $begin; End = $end; Raw = $Line.Substring($restStart, $end - $restStart)
    })
    if (-not $closed) { break }
    $pos = $end
  }
  [pscustomobject]@{ Statements = $statements.ToArray(); Open = $open; Trailing = $trailing }
}

# The assignments of .env (Lines) as Compose reads them: Assignments, each
# with Index (its line), Key, Rest (the text after its `=` or `:` on that
# line, through the closing quote of a quoted value), Raw (the same, with the
# lines a quoted value continues on joined by LF), Begin, End (where its text
# starts and ends in the part of the line it was read from), Shift (where that
# part starts in the line: after the quote that closes a value begun on an
# earlier line), Ordinal (its place among the assignments of that part) and
# Spans (its quoted value continues on a later line) and Trailing (its line
# has, after a value it closes, text that is no assignment or comment). Lines inside a quoted
# value that continues from an earlier line assign nothing. Unclosed is the
# number of the line (from 1) where a quoted value that is never closed starts
# (Compose refuses such a file); the lines after it are then read on their
# own. With Var, only lines that mention Var or a quote are read.
function Get-EnvAssignments {
  param([string[]]$Lines, [string]$Var = '')
  if ($null -eq $Lines) { $Lines = @() }
  $found = [System.Collections.Generic.List[object]]::new()
  $held = [System.Collections.Generic.List[object]]::new()
  $continued = [System.Collections.Generic.List[string]]::new()
  $quotes = [char[]]@([char]"'", [char]'"')
  $quote = $null
  $opener = $null
  for ($i = 0; $i -lt $Lines.Count; $i++) {
    $line = $Lines[$i]
    $text = $line
    $shift = 0
    if ($null -ne $quote) {
      $close = Get-EnvQuoteClose $quote $line
      if ($close -lt 0) {
        $continued.Add($line)
        if ((-not $Var) -or $line.IndexOf($Var, [StringComparison]::Ordinal) -ge 0) {
          $assignment = Split-EnvLine $line
          if ($null -ne $assignment) {
            $held.Add([pscustomobject]@{
              Index = $i; Key = $assignment.Key; Rest = $assignment.Rest; Raw = $assignment.Rest
              Begin = 0; End = 0; Shift = 0; Ordinal = 0; Spans = $false; Trailing = $false
            })
          }
        }
        continue
      }
      # The value ends here; what follows its closing quote is read again.
      $continued.Add($line.Substring(0, $close + 1))
      $opener.Raw = $opener.Rest + "`n" + ($continued -join "`n")
      $continued.Clear()
      $quote = $null
      $opener = $null
      $held.Clear()
      $shift = $close + 1
      $text = $line.Substring($shift)
    }
    $wanted = (-not $Var) -or $text.IndexOf($Var, [StringComparison]::Ordinal) -ge 0
    if (-not $wanted -and $text.IndexOfAny($quotes) -lt 0) { continue }
    $scan = Get-EnvLineStatements $text
    $ordinal = 0
    $entry = $null
    foreach ($statement in $scan.Statements) {
      $entry = [pscustomobject]@{
        Index = $i; Key = $statement.Key; Rest = $statement.Raw; Raw = $statement.Raw
        Begin = $statement.Begin; End = $statement.End; Shift = $shift; Ordinal = $ordinal; Spans = $false
        Trailing = $scan.Trailing
      }
      $found.Add($entry)
      $ordinal++
    }
    if ($null -ne $scan.Open) {
      $quote = $scan.Open
      $opener = $entry
      $entry.Spans = $true
    }
  }
  $unclosed = $null
  if ($null -ne $quote) {
    $unclosed = $opener.Index + 1
    $opener.Spans = $false
    $found.AddRange($held)
  }
  [pscustomobject]@{ Assignments = $found.ToArray(); Unclosed = $unclosed }
}

# Says that the quoted value starting on line Line of .env is never closed.
# The line's number, not the text before its `=` or `:`, which on a
# malformed line can be part of a value.
function Get-EnvUnclosedQuoteMessage {
  param([int]$Line)
  "The quoted value that starts on line $Line of .env is never closed, so Docker Compose cannot read .env; close it by hand (.env unchanged)"
}

# Text inside double quotes with Compose's escapes decoded. \$ gives Dollar,
# by default $: Compose turns it into $$, which interpolation reads as $.
function ConvertFrom-EnvEscapes {
  param([string]$Text, [string]$Dollar = '$')
  $out = ''
  for ($i = 0; $i -lt $Text.Length; $i++) {
    $c = $Text[$i]
    if ($c -ceq [char]'\' -and $i + 1 -lt $Text.Length) {
      $i++
      $next = [string]$Text[$i]
      switch -CaseSensitive ($next) {
        'a' { $out += [char]7 }
        'b' { $out += [char]8 }
        'f' { $out += [char]12 }
        'n' { $out += [char]10 }
        'r' { $out += [char]13 }
        't' { $out += [char]9 }
        'v' { $out += [char]11 }
        '\' { $out += '\' }
        '$' { $out += $Dollar }
        '0' {
          # As compose-go's expandEscapes: \0 takes up to three digits; three
          # octal ones up to 0377 give that code point, else the 0 is dropped.
          $digits = ''
          while ($digits.Length -lt 3 -and $i + 1 -lt $Text.Length -and [string]$Text[$i + 1] -cmatch '^[0-9]$') {
            $i++
            $digits += $Text[$i]
          }
          if ($digits -cmatch '^[0-3][0-7][0-7]$') {
            $out += [char][Convert]::ToInt32($digits, 8)
          } else {
            $out += '\' + $digits
          }
        }
        default { $out += '\' + $next }
      }
    } else {
      $out += $c
    }
  }
  return $out
}

# Text after Compose's interpolation, when it names no variable: each `$$`
# gives `$`. $null for any other `$`, which names a variable (`$NAME`,
# `${NAME}`) or is one Compose refuses.
function Resolve-EnvDollars {
  param([string]$Text)
  $out = ''
  for ($i = 0; $i -lt $Text.Length; $i++) {
    $c = $Text[$i]
    if ($c -cne [char]'$') { $out += $c; continue }
    if ($i + 1 -ge $Text.Length -or $Text[$i + 1] -cne [char]'$') { return $null }
    $out += '$'
    $i++
  }
  return $out
}

# Raw, the text after `=`, as Compose reads it. With -Interpolate, as Compose
# interpolates it when that needs no variable (see Resolve-EnvDollars; \$ in
# double quotes gives `$`, single-quoted values are taken as they are), or
# $null.
function ConvertFrom-EnvRawValue {
  param([string]$Raw, [switch]$Interpolate)
  $spaces = Get-EnvSpaceChars
  $isSpace = Get-EnvIsSpaceChars
  $value = $Raw.TrimStart($isSpace)
  if ($value.Length -gt 0 -and ($value[0] -ceq [char]"'" -or $value[0] -ceq [char]'"')) {
    $quote = $value[0]
    $chars = ''
    $escaped = $false
    for ($i = 1; $i -lt $value.Length; $i++) {
      $c = $value[$i]
      if ($c -cne $quote) {
        # In either kind of quotes a backslash before the quote keeps it from
        # ending the value; any other pair is put back as written.
        if (-not $escaped -and $c -ceq [char]'\') { $escaped = $true; continue }
        if ($escaped) { $escaped = $false; $chars += '\' }
        $chars += $c
      } elseif ($escaped) {
        $escaped = $false
        $chars += $c
      } else {
        if ($quote -ceq [char]"'") { return $chars }
        if (-not $Interpolate) { return (ConvertFrom-EnvEscapes $chars) }
        # \$ becomes $$ here, as in Compose, so Resolve-EnvDollars reads it as $.
        return (Resolve-EnvDollars (ConvertFrom-EnvEscapes $chars '$$'))
      }
    }
  }
  # Unquoted, or a quote this line does not close: read as written.
  $cut = $value.IndexOf(' #', [StringComparison]::Ordinal)
  if ($cut -ge 0) { $value = $value.Substring(0, $cut) }
  $value = $value.TrimEnd($spaces)
  if ($Interpolate) { return (Resolve-EnvDollars $value) }
  return $value
}

# The text after `=` on .env's last line assigning Var, or $null when none
# does.
function Get-EnvRawValue {
  param([string]$Var)
  $raw = $null
  foreach ($assignment in (Get-EnvAssignments @(Read-EnvLines) $Var).Assignments) {
    if ($assignment.Key -ceq $Var) { $raw = $assignment.Raw }
  }
  return $raw
}

# Value of Var in .env (its last line), or '' when unset.
function Get-EnvValue {
  param([string]$Var)
  $raw = Get-EnvRawValue $Var
  if ($null -eq $raw) { return '' }
  return (ConvertFrom-EnvRawValue $raw)
}

# Var as Compose resolves it: exported in the shell (even empty), else from
# .env; Default when that is empty.
function Get-ComposeEnvValue {
  param([string]$Var, [string]$Default = '')
  $value = [Environment]::GetEnvironmentVariable($Var)
  if ($null -eq $value) { $value = Get-EnvValue $Var }
  if (-not $value) { $value = $Default }
  $value
}

# Var's value in .env after Compose's interpolation, of which only `$$` (and
# \$ in double quotes), giving `$`, is done here; single-quoted values are
# taken as they are, and no line assigning Var gives ''. $null when the value
# holds any other `$`.
function Get-EnvInterpolatedValue {
  param([string]$Var)
  $raw = Get-EnvRawValue $Var
  if ($null -eq $raw) { return '' }
  return (ConvertFrom-EnvRawValue $raw -Interpolate)
}

# Var as Compose hands it to a container: exported in the shell (even empty),
# else .env's value as Get-EnvInterpolatedValue reads it, $null included.
function Get-ComposeEnvInterpolated {
  param([string]$Var)
  $value = [Environment]::GetEnvironmentVariable($Var)
  if ($null -ne $value) { return $value }
  return (Get-EnvInterpolatedValue $Var)
}

# Value written so that Get-EnvValue and Compose both read it back, by the
# rules of _env_format_value in bin/lib/env.sh: as it is when nothing in it
# means anything to Compose; else in single quotes when it holds no single
# quote, CR or LF and does not end in a backslash; else in double quotes with
# \ " $ LF CR written as \\ \" \$ \n \r.
function Format-EnvValue {
  param([string]$Value)
  $spaces = Get-EnvSpaceChars
  $special = [char[]]@([char]"'", [char]'"', [char]'$', [char]'\', [char]13, [char]10)
  if ($Value.IndexOf(' #', [StringComparison]::Ordinal) -lt 0 -and
      -not $Value.StartsWith('#', [StringComparison]::Ordinal) -and
      $Value.IndexOfAny($special) -lt 0 -and
      $Value.Trim($spaces) -ceq $Value) {
    return $Value
  }
  $breaksSingleQuotes = [char[]]@([char]"'", [char]13, [char]10)
  if ($Value.IndexOfAny($breaksSingleQuotes) -lt 0 -and -not $Value.EndsWith('\', [StringComparison]::Ordinal)) {
    return "'" + $Value + "'"
  }
  $escaped = $Value.Replace('\', '\\').Replace('"', '\"').Replace('$', '\$').Replace("`n", '\n').Replace("`r", '\r')
  return '"' + $escaped + '"'
}

# Why Set-EnvValue would refuse to write Var, given Parsed (Get-EnvAssignments
# of .env for Var), never naming a value: a quoted value that is never closed
# (naming the line it starts on, whichever assignment it belongs to), else
# Var's quoted value continuing on another line (naming Var), the order
# set_env_var in bin/lib/env.sh checks them in. '' when it would write.
function Get-EnvSetRefusal {
  param([string]$Var, $Parsed)
  if ($null -ne $Parsed.Unclosed) { return (Get-EnvUnclosedQuoteMessage $Parsed.Unclosed) }
  foreach ($assignment in $Parsed.Assignments) {
    if ($assignment.Key -cne $Var) { continue }
    if ($assignment.Trailing) {
      return "$Var is on line $([int]$assignment.Index + 1) of .env, which has text after a quoted value that is not an assignment, so Docker Compose cannot read .env; fix that line by hand (.env unchanged)"
    }
  }
  foreach ($assignment in $Parsed.Assignments) {
    if ($assignment.Key -cne $Var) { continue }
    if ($assignment.Spans) { return "$Var in .env spans more than one line; edit it by hand (.env unchanged)" }
  }
  return ''
}

# Why Set-EnvValue would refuse to write Var to .env as it is now ('' when it
# would write), so a caller can check before it changes .env another way.
function Get-EnvWriteRefusal {
  param([string]$Var)
  return (Get-EnvSetRefusal $Var (Get-EnvAssignments @(Read-EnvLines) $Var))
}

# Set Var=Val in .env: one `Var=` assignment replaces every assignment Compose
# would read Var from (an indented or `export Var=` line further down would
# otherwise win), or is appended. Only the assignment is replaced: what else
# its line holds (`A="x" Var=1 B=2` has three assignments) stays, and the new
# value is then written in quotes, so that Compose ends it where the rest of
# the line starts. A line left with nothing is dropped. Lines inside a quoted
# value that continues across lines are kept as they are, apart from what
# follows the quote that closes it. Throws, with .env unchanged and never
# naming a value, as Get-EnvSetRefusal says.
function Set-EnvValue {
  param([string]$Var, [string]$Val)
  $formatted = Format-EnvValue $Val
  $lines = @(Read-EnvLines)
  $parsed = Get-EnvAssignments $lines $Var
  $refusal = Get-EnvSetRefusal $Var $parsed
  if ($refusal) { throw $refusal }
  $spaces = Get-EnvSpaceChars
  $targets = @{}
  foreach ($assignment in $parsed.Assignments) {
    if ($assignment.Key -cne $Var) { continue }
    $at = [int]$assignment.Index
    if (-not $targets.ContainsKey($at)) { $targets[$at] = [System.Collections.Generic.List[object]]::new() }
    $targets[$at].Add($assignment)
  }
  $found = $false
  $out = @()
  for ($i = 0; $i -lt $lines.Count; $i++) {
    if (-not $targets.ContainsKey($i)) {
      $out += $lines[$i]
      continue
    }
    $items = $targets[$i]
    $shift = [int]$items[0].Shift
    $text = $lines[$i].Substring($shift)
    $rebuilt = ''
    $cursor = 0
    foreach ($item in $items) {
      # Indentation before a line's first assignment is not kept.
      if ($item.Ordinal -gt 0 -or $shift -gt 0) { $rebuilt += $text.Substring($cursor, $item.Begin - $cursor) }
      if (-not $found) {
        $value = $formatted
        if ($text.Substring($item.End).TrimStart($spaces).Length -gt 0 -and
            -not $value.StartsWith("'", [StringComparison]::Ordinal) -and
            -not $value.StartsWith('"', [StringComparison]::Ordinal)) {
          $value = "'" + $value + "'"
        }
        $rebuilt += $Var + '=' + $value
        $found = $true
      }
      $cursor = [int]$item.End
    }
    $rebuilt += $text.Substring($cursor)
    if ($shift -eq 0 -and $rebuilt.TrimStart($spaces).Length -eq 0) { continue }
    $out += $lines[$i].Substring(0, $shift) + $rebuilt
  }
  if (-not $found) { $out += $Var + '=' + $formatted }
  Write-EnvLines $out
}

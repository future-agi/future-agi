# .env access for bin/install.ps1, which dot-sources this file from the
# repository root.
#
# .env is read the way Docker Compose reads it, as bin/lib/env.sh describes
# (the same rules and the same limits): an optional `export ` and blanks
# around the key, ` #` comments on unquoted values, whitespace at both ends of
# an unquoted value trimmed (Unicode spaces included), a backslash-escaped
# quote not ending a quoted value, single quotes otherwise literal, Compose's
# escapes decoded in double quotes, the last line wins. Get-EnvValue never
# expands `$`; Get-ComposeEnvInterpolated resolves `$$` and refuses the rest.
# ReadAllLines drops a UTF-8 BOM and the CR of CRLF line ends.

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
function Write-EnvLines {
  param([string[]]$Lines)
  $utf8 = [System.Text.UTF8Encoding]::new($false)
  [System.IO.File]::WriteAllLines((Join-Path (Get-Location) '.env'), [string[]]$Lines, $utf8)
}

# Whitespace as Go's unicode.IsSpace (Compose's parser) defines it, the set
# bin/lib/env.sh trims: listed rather than left to Char.IsWhiteSpace, so every
# PowerShell version trims exactly these.
function Get-EnvSpaceChars {
  $codes = @(0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x20, 0x85, 0xA0, 0x1680) + @(0x2000..0x200A) +
    @(0x2028, 0x2029, 0x202F, 0x205F, 0x3000)
  return , [char[]]$codes
}

# The key a .env line assigns and the text after its `=` (Key, Rest), or
# $null for blank lines, comments and other lines that assign nothing.
function Split-EnvLine {
  param([string]$Line)
  $spaces = Get-EnvSpaceChars
  $text = $Line.TrimStart($spaces)
  if ($text -cmatch '^export[ \t\f\r]') { $text = $text.Substring(6).TrimStart($spaces) }
  $eq = $text.IndexOf([char]'=')
  if ($text.StartsWith('#', [StringComparison]::Ordinal) -or $eq -lt 0) { return $null }
  [pscustomobject]@{ Key = $text.Substring(0, $eq).TrimEnd($spaces); Rest = $text.Substring($eq + 1) }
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
  $value = $Raw.TrimStart($spaces)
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
  foreach ($line in @(Read-EnvLines)) {
    if ($line.IndexOf($Var, [StringComparison]::Ordinal) -lt 0) { continue }
    $assignment = Split-EnvLine $line
    if ($null -ne $assignment -and $assignment.Key -ceq $Var) { $raw = $assignment.Rest }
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

# Var as Compose resolves it: exported in the shell, else from .env, else
# Default.
function Get-ComposeEnvValue {
  param([string]$Var, [string]$Default = '')
  $value = [Environment]::GetEnvironmentVariable($Var)
  if (-not $value) { $value = Get-EnvValue $Var }
  if (-not $value) { $value = $Default }
  $value
}

# Var as Compose hands it to a container: exported in the shell, else .env's
# value after interpolation, of which only `$$` (and \$ in double quotes),
# giving `$`, is done here. $null when .env's value holds any other `$`.
function Get-ComposeEnvInterpolated {
  param([string]$Var)
  $value = [Environment]::GetEnvironmentVariable($Var)
  if ($value) { return $value }
  $raw = Get-EnvRawValue $Var
  if ($null -eq $raw) { return '' }
  return (ConvertFrom-EnvRawValue $raw -Interpolate)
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

# Set Var=Val in .env: one `Var=` line replaces every line Compose would read
# Var from (an indented or `export Var=` line further down would otherwise
# win), or is appended.
function Set-EnvValue {
  param([string]$Var, [string]$Val)
  $entry = $Var + '=' + (Format-EnvValue $Val)
  $found = $false
  $out = @()
  foreach ($line in @(Read-EnvLines)) {
    $assignment = $null
    if ($line.IndexOf($Var, [StringComparison]::Ordinal) -ge 0) { $assignment = Split-EnvLine $line }
    if ($null -ne $assignment -and $assignment.Key -ceq $Var) {
      if (-not $found) { $out += $entry; $found = $true }
    } else {
      $out += $line
    }
  }
  if (-not $found) { $out += $entry }
  Write-EnvLines $out
}

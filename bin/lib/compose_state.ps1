# The configuration Docker Compose will use, and the containers it runs, as
# bin/install.ps1 reads them for deployment telemetry: the twin of
# bin/lib/compose_state.sh, with the same records, service lists, inspect
# template, value rules and states (that file describes them). Dot-sourced by
# bin/install.ps1, whose $DcCmd, $DcArgs, $DcText and $ComposeRenders (true
# when that Compose prints its configuration as JSON) Get-ComposeRender uses,
# and whose Invoke-Probe runs docker.
#
# A C# helper, compiled at run time, starts docker itself, reads its output
# as UTF-8 and returns only records, so no value reaches a PowerShell
# variable (Set-PSDebug does not trace compiled code). When the helper
# cannot be compiled, the render is unknown and the containers are
# inspected through docker directly, in a runspace of their own: the
# output holds only the three selected entries, whose values pass through
# variables of that runspace only, and Set-PSDebug traces only the runspace
# it was set in. Only the records come back. No other entry reaches
# PowerShell.

$ComposeTelemetryKeys = [string[]]@('DO_NOT_TRACK', 'FUTURE_AGI_ANALYTICS', 'FUTURE_AGI_TELEMETRY_DISABLED')

# This file, which that runspace dot-sources for the functions below.
$ComposeStatePath = $PSCommandPath

# What that runspace runs (Get-ComposeInventoryWithoutHelper starts it):
# this file, then Read-ComposeInventoryRecords in the caller's location.
$ComposeInventoryScript = @'
param([string]$StatePath, [string]$Location, [string[]]$Ids)
$ErrorActionPreference = 'Stop'
. $StatePath
Set-Location -LiteralPath $Location -ErrorAction SilentlyContinue
Read-ComposeInventoryRecords $Ids
'@

# As COMPOSE_INSPECT_FORMAT in bin/lib/compose_state.sh. Single quotes keep
# its backquotes; it holds no double quote, which Windows PowerShell 5.1 drops
# from a native command's arguments.
$ComposeInspectFormat = '{{json (index .Config.Labels `com.docker.compose.service`)}} {{json .Config.Image}} {{json .Name}}{{range .Config.Env}}{{if eq (index (split . `=`) 0) `DO_NOT_TRACK` `FUTURE_AGI_ANALYTICS` `FUTURE_AGI_TELEMETRY_DISABLED`}} {{json .}}{{end}}{{end}}'

# C# 5, so Windows PowerShell 5.1 compiles it too.
$ComposeStateSource = @'
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Text;

namespace FutureAgi.Install
{
    public static class ComposeState
    {
        // Why the last Render or Inspect returned null: config, parse, name
        // or inspect.
        public static string Cause = "";

        static readonly string[] TelemetryKeys = { "DO_NOT_TRACK", "FUTURE_AGI_ANALYTICS", "FUTURE_AGI_TELEMETRY_DISABLED" };
        static readonly string[] OnValues = { "1", "true", "yes", "on" };
        const string Safe = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._:/@+-";

        // Runs fileName with arguments in workingDirectory, COMPOSE_FILE set
        // to composeFile when that is neither null nor empty, else left as
        // this process has it (PowerShell passes $null for a string as an
        // empty string); stdout as UTF-8, stderr discarded.
        static string Run(string fileName, string arguments, string workingDirectory, string composeFile, out int exitCode)
        {
            ProcessStartInfo info = new ProcessStartInfo(fileName, arguments);
            info.UseShellExecute = false;
            info.CreateNoWindow = true;
            info.RedirectStandardOutput = true;
            info.RedirectStandardError = true;
            info.StandardOutputEncoding = new UTF8Encoding(false);
            info.WorkingDirectory = workingDirectory;
            if (!string.IsNullOrEmpty(composeFile)) info.EnvironmentVariables["COMPOSE_FILE"] = composeFile;
            using (Process process = new Process())
            {
                process.StartInfo = info;
                process.ErrorDataReceived += delegate(object sender, DataReceivedEventArgs e) { };
                process.Start();
                process.BeginErrorReadLine();
                string text = process.StandardOutput.ReadToEnd();
                process.WaitForExit();
                exitCode = process.ExitCode;
                return text;
            }
        }

        // The records of `config --format json`, or null (Cause says why).
        public static string[] Render(string fileName, string arguments, string workingDirectory, string composeFile)
        {
            Cause = "config";
            string text;
            int exitCode;
            try { text = Run(fileName, arguments, workingDirectory, composeFile, out exitCode); }
            catch (Exception) { return null; }
            if (exitCode != 0 || text.Trim().Length == 0) return null;
            RenderReader reader = new RenderReader(text);
            if (!reader.Read()) { Cause = "parse"; return null; }
            if (string.IsNullOrEmpty(reader.Project)) { Cause = "name"; return null; }
            return reader.Records();
        }

        // The records of the inspect template's lines, or null.
        public static string[] Inspect(string fileName, string arguments, string workingDirectory)
        {
            Cause = "inspect";
            string text;
            int exitCode;
            try { text = Run(fileName, arguments, workingDirectory, null, out exitCode); }
            catch (Exception) { return null; }
            if (exitCode != 0) return null;
            List<string> records = new List<string>();
            foreach (string raw in text.Split('\n'))
            {
                string line = raw;
                if (line.Length > 0 && line[line.Length - 1] == '\r') line = line.Substring(0, line.Length - 1);
                if (line.Length == 0) continue;
                string record = InspectRecord(line);
                if (record == null) return null;
                records.Add(record);
            }
            return records.ToArray();
        }

        // One record from a line of the inspect template, or null.
        public static string InspectRecord(string line)
        {
            Json json = new Json(line);
            string service = null, image = null, name = null;
            string[] keys = { "absent", "absent", "absent" };
            int field = 0;
            while (!json.AtEnd())
            {
                if (json.Peek() != '"') return null;
                string text = json.String();
                if (json.Failed) return null;
                bool bad = json.BadEscape || !IsAscii(text);
                field++;
                if (field == 1) service = bad ? "\u001c" : text;
                else if (field == 2) image = bad ? "?" : text;
                else if (field == 3) name = bad ? "\u001c" : text;
                else
                {
                    int equals = text.IndexOf('=');
                    if (equals < 0) continue;
                    string key = text.Substring(0, equals);
                    int slot = Array.IndexOf(TelemetryKeys, key);
                    if (slot < 0) continue;
                    keys[slot] = json.BadEscape ? "unreadable" : Classify(key, text.Substring(equals + 1));
                }
            }
            if (field < 3) return null;
            if (name.Length > 0 && name[0] == '/') name = name.Substring(1);
            return "S " + Clean(service) + " " + Clean(image) + " 0 0 " + keys[0] + " " + keys[1] + " " + keys[2] + " " + Clean(name);
        }

        static bool IsPySpace(char c)
        {
            return (c >= '\t' && c <= '\r') || (c >= '\u001c' && c <= ' ') || c == '\u0085' || c == 0xA0
                || c == 0x1680 || (c >= 0x2000 && c <= 0x200A) || c == 0x2028 || c == 0x2029
                || c == 0x202F || c == 0x205F || c == 0x3000;
        }

        static bool IsAscii(string text)
        {
            foreach (char c in text) if (c < '\u0001' || c > '\u007f') return false;
            return true;
        }

        // The class of a telemetry value, as the app reads it.
        public static string Classify(string key, string value)
        {
            if (value == null) return "unreadable";
            int low = 0, high = value.Length - 1;
            while (low <= high && IsPySpace(value[low])) low++;
            while (high >= low && IsPySpace(value[high])) high--;
            StringBuilder text = new StringBuilder();
            for (int i = low; i <= high; i++)
            {
                char c = value[i];
                if (c < '\u0001' || c > '\u007f') return "unreadable";
                text.Append(c >= 'A' && c <= 'Z' ? (char)(c + 32) : c);
            }
            string v = text.ToString();
            bool on = Array.IndexOf(OnValues, v) >= 0;
            if (key == "DO_NOT_TRACK") return v.Length > 0 && v != "0" ? "off" : "set";
            if (key == "FUTURE_AGI_ANALYTICS") return on ? "set" : "off";
            return on ? "off" : "set";
        }

        static string Clean(string text)
        {
            if (string.IsNullOrEmpty(text)) return "-";
            StringBuilder clean = new StringBuilder();
            foreach (char c in text) clean.Append(Safe.IndexOf(c) >= 0 ? c : '_');
            return clean.ToString();
        }

        sealed class Json
        {
            readonly string s;
            int pos;
            public bool Failed;
            public bool BadEscape;

            public Json(string text) { s = text; pos = 0; }

            void SkipSpace()
            {
                while (pos < s.Length && (s[pos] == ' ' || s[pos] == '\t' || s[pos] == '\n' || s[pos] == '\r')) pos++;
            }

            public bool AtEnd() { SkipSpace(); return pos >= s.Length; }

            public char Peek() { SkipSpace(); return pos < s.Length ? s[pos] : '\0'; }

            public bool Take(char c)
            {
                if (Peek() != c) return false;
                pos++;
                return true;
            }

            // A JSON string, decoded. BadEscape is set for an escape other
            // than \" \\ \/ \n \r \t \uXXXX; anything that is not a string
            // fails.
            public string String()
            {
                BadEscape = false;
                if (!Take('"')) { Failed = true; return null; }
                StringBuilder text = new StringBuilder();
                while (pos < s.Length)
                {
                    char c = s[pos++];
                    if (c == '"') return text.ToString();
                    if (c < ' ') break;
                    if (c != '\\') { text.Append(c); continue; }
                    if (pos >= s.Length) break;
                    char e = s[pos++];
                    if (e == '"' || e == '\\' || e == '/') text.Append(e);
                    else if (e == 'n') text.Append('\n');
                    else if (e == 'r') text.Append('\r');
                    else if (e == 't') text.Append('\t');
                    else if (e == 'u')
                    {
                        if (pos + 4 > s.Length) break;
                        int code = 0;
                        for (int k = 0; k < 4; k++)
                        {
                            int digit = "0123456789abcdef".IndexOf(char.ToLowerInvariant(s[pos + k]));
                            if (digit < 0) { Failed = true; return null; }
                            code = code * 16 + digit;
                        }
                        pos += 4;
                        text.Append((char)code);
                    }
                    else BadEscape = true;
                }
                Failed = true;
                return null;
            }

            // true, false, null or a number; anything else fails.
            public string Literal()
            {
                SkipSpace();
                int start = pos;
                while (pos < s.Length && ",]}: \t\r\n{[\"".IndexOf(s[pos]) < 0) pos++;
                string word = s.Substring(start, pos - start);
                if (word == "true" || word == "false" || word == "null" || IsNumber(word)) return word;
                Failed = true;
                return null;
            }

            // A number as JSON writes it: an optional minus, 0 or digits
            // not starting with 0, then optionally a dot and digits, then
            // optionally e or E, an optional sign and digits.
            static bool IsNumber(string word)
            {
                int i = 0, n = word.Length;
                if (i < n && word[i] == '-') i++;
                if (i >= n) return false;
                if (word[i] == '0') i++;
                else if (word[i] >= '1' && word[i] <= '9') { while (i < n && IsDigit(word[i])) i++; }
                else return false;
                if (i < n && word[i] == '.')
                {
                    i++;
                    int fraction = i;
                    while (i < n && IsDigit(word[i])) i++;
                    if (i == fraction) return false;
                }
                if (i < n && (word[i] == 'e' || word[i] == 'E'))
                {
                    i++;
                    if (i < n && (word[i] == '+' || word[i] == '-')) i++;
                    int exponent = i;
                    while (i < n && IsDigit(word[i])) i++;
                    if (i == exponent) return false;
                }
                return i == n;
            }

            static bool IsDigit(char c) { return c >= '0' && c <= '9'; }

            // Reads past one value of any kind.
            public void Skip()
            {
                char c = Peek();
                if (c == '{')
                {
                    pos++;
                    if (Take('}')) return;
                    do
                    {
                        String();
                        if (Failed) return;
                        if (!Take(':')) { Failed = true; return; }
                        Skip();
                        if (Failed) return;
                    } while (Take(','));
                    if (!Take('}')) Failed = true;
                    return;
                }
                if (c == '[')
                {
                    pos++;
                    if (Take(']')) return;
                    do
                    {
                        Skip();
                        if (Failed) return;
                    } while (Take(','));
                    if (!Take(']')) Failed = true;
                    return;
                }
                if (c == '"') { String(); return; }
                Literal();
            }
        }

        sealed class Service
        {
            public string Image = "-";
            public bool Build;
            public bool EnvFile;
            public bool EnvBad;
            public string[] Keys = { "absent", "absent", "absent" };
        }

        sealed class RenderReader
        {
            readonly Json json;
            public string Project;
            readonly List<string> order = new List<string>();
            readonly Dictionary<string, Service> services = new Dictionary<string, Service>(StringComparer.Ordinal);

            public RenderReader(string text) { json = new Json(text); }

            public bool Read()
            {
                if (!json.Take('{')) return false;
                if (!json.Take('}'))
                {
                    do
                    {
                        string key = json.String();
                        bool bad = json.BadEscape;
                        if (json.Failed || !json.Take(':')) return false;
                        if (!bad && key == "name") ReadName();
                        else if (!bad && key == "services") ReadServices();
                        else json.Skip();
                        if (json.Failed) return false;
                    } while (json.Take(','));
                    if (!json.Take('}')) return false;
                }
                return json.AtEnd() && !json.Failed;
            }

            void ReadName()
            {
                if (json.Peek() != '"') { Project = ""; json.Skip(); return; }
                string name = json.String();
                Project = (json.Failed || json.BadEscape || !IsAscii(name)) ? "" : name;
            }

            void ReadServices()
            {
                if (json.Peek() != '{') { json.Skip(); return; }
                json.Take('{');
                if (json.Take('}')) return;
                do
                {
                    string name = json.String();
                    bool bad = json.BadEscape;
                    if (json.Failed || !json.Take(':')) { json.Failed = true; return; }
                    if (bad || !IsAscii(name)) name = "\u001c";
                    if (json.Peek() == '{') ReadService(name);
                    else json.Skip();
                    if (json.Failed) return;
                } while (json.Take(','));
                if (!json.Take('}')) json.Failed = true;
            }

            void ReadService(string name)
            {
                Service service;
                if (!services.TryGetValue(name, out service))
                {
                    service = new Service();
                    services[name] = service;
                    order.Add(name);
                }
                json.Take('{');
                if (json.Take('}')) return;
                do
                {
                    string key = json.String();
                    bool bad = json.BadEscape;
                    if (json.Failed || !json.Take(':')) { json.Failed = true; return; }
                    char next = json.Peek();
                    if (bad)
                    {
                        json.Skip();
                    }
                    else if (key == "image" && next == '"')
                    {
                        string image = json.String();
                        service.Image = (json.Failed || json.BadEscape || !IsAscii(image)) ? "?" : image;
                    }
                    else if (key == "environment" && next == '{')
                    {
                        ReadEnvironment(service);
                    }
                    else if (key == "image" || key == "build" || key == "env_file" || key == "environment")
                    {
                        bool present = true;
                        if (next == '{' || next == '[' || next == '"') json.Skip();
                        else present = json.Literal() != "null";
                        if (json.Failed) return;
                        if (present)
                        {
                            if (key == "image") service.Image = "?";
                            else if (key == "build") service.Build = true;
                            else if (key == "env_file") service.EnvFile = true;
                            else service.EnvBad = true;
                        }
                    }
                    else
                    {
                        json.Skip();
                    }
                    if (json.Failed) return;
                } while (json.Take(','));
                if (!json.Take('}')) json.Failed = true;
            }

            void ReadEnvironment(Service service)
            {
                json.Take('{');
                if (json.Take('}')) return;
                do
                {
                    string key = json.String();
                    bool bad = json.BadEscape;
                    if (json.Failed || !json.Take(':')) { json.Failed = true; return; }
                    int slot = bad ? -1 : Array.IndexOf(TelemetryKeys, key);
                    if (slot < 0)
                    {
                        json.Skip();
                    }
                    else
                    {
                        char next = json.Peek();
                        if (next == '"')
                        {
                            string value = json.String();
                            if (!json.Failed) service.Keys[slot] = json.BadEscape ? "unreadable" : Classify(key, value);
                        }
                        else if (next == '{' || next == '[')
                        {
                            json.Skip();
                            service.Keys[slot] = "unreadable";
                        }
                        else if (json.Literal() != "null")
                        {
                            service.Keys[slot] = "unreadable";
                        }
                    }
                    if (json.Failed) return;
                } while (json.Take(','));
                if (!json.Take('}')) json.Failed = true;
            }

            public string[] Records()
            {
                List<string> lines = new List<string>();
                lines.Add("N " + Clean(Project));
                foreach (string name in order)
                {
                    Service service = services[name];
                    string[] keys = service.EnvBad ? new string[] { "unreadable", "unreadable", "unreadable" } : service.Keys;
                    lines.Add("S " + Clean(name) + " " + Clean(service.Image) + " " + (service.Build ? "1" : "0") + " "
                        + (service.EnvFile ? "1" : "0") + " " + keys[0] + " " + keys[1] + " " + keys[2] + " -");
                }
                return lines.ToArray();
            }
        }
    }
}
'@

# The compiled helper type, compiling it on first use; $null when it cannot
# be compiled (Add-Type fails, or the session does not allow it).
function Get-ComposeStateHelper {
  $type = 'FutureAgi.Install.ComposeState' -as [type]
  if ($null -ne $type) { return $type }
  try {
    Add-Type -TypeDefinition $ComposeStateSource -Language CSharp -ErrorAction Stop | Out-Null
  } catch {
    return $null
  }
  return ('FutureAgi.Install.ComposeState' -as [type])
}

# Services whose image runs the app, and with it the telemetry sender. Names
# compare ordinally, as in bin/lib/compose_state.sh. The clickhouse and peerdb
# names, here and below, are of releases before TrajectDB: an upgrade can still
# find their containers.
function Test-ComposeServiceSender {
  param([string]$Service)
  $names = [string[]]@('app', 'backend', 'worker',
    'postgres-schema-bootstrap', 'trajectdb-bootstrap',
    'metrics-schema-bootstrap', 'post-rollout-reconcile',
    'clickhouse-native-bootstrap', 'clickhouse-cdc-bootstrap', 'peerdb-temporal-init', 'peerdb-init')
  if ([Array]::IndexOf($names, $Service) -ge 0) { return $true }
  return $Service.StartsWith('worker-', [StringComparison]::Ordinal)
}

# The shipped services that never send it, whatever keys they carry, by
# their exact names: a service of another name is judged by its image and
# keys. serving is the model server, an app of its own that sends none.
function Test-ComposeServiceNonSender {
  param([string]$Service)
  $names = [string[]]@('frontend', 'agentcc-gateway', 'code-executor', 'serving', 'rabbitmq',
    'postgres', 'trajectdb', 'trajectdb-pg-mirror', 'clickhouse', 'redis', 'minio',
    'temporal', 'temporal-ui', 'temporal-admin-tools',
    'peerdb-catalog', 'peerdb-temporal', 'peerdb-minio', 'peerdb-server', 'peerdb-ui',
    'peerdb-flow-api', 'peerdb-flow-worker', 'peerdb-flow-snapshot-worker',
    'property-catalog-clickhouse-bootstrap', 'property-catalog-kafka',
    'property-catalog-kafka-volume-init', 'property-catalog-runtime-volume-init',
    'property-catalog-topic-init',
    'fi-collector', 'fi-property-catalog-consumer')
  return ([Array]::IndexOf($names, $Service) -ge 0)
}

# Image without its tag or digest, after a /.
function Get-ComposeImagePath {
  param([string]$Image)
  $repository = ($Image -split '@', 2)[0]
  $last = ($repository -split '/')[-1]
  if ($last.Contains(':')) { $repository = $repository.Substring(0, $repository.LastIndexOf([char]':')) }
  return '/' + $repository
}

# Whether Image is the app's (futureagi/standalone, futureagi/future-agi or
# futureagi/future-agi-simulation-runner), from any registry, with any tag or
# digest.
function Test-ComposeImageSender {
  param([string]$Image)
  $path = Get-ComposeImagePath $Image
  foreach ($name in @('/futureagi/standalone', '/futureagi/future-agi', '/futureagi/future-agi-simulation-runner')) {
    if ($path.EndsWith($name, [StringComparison]::Ordinal)) { return $true }
  }
  return $false
}

# Whether Image is the model server's (futureagi/serving), from any registry,
# with any tag or digest: it runs no telemetry sender.
function Test-ComposeImageNonSender {
  param([string]$Image)
  return (Get-ComposeImagePath $Image).EndsWith('/futureagi/serving', [StringComparison]::Ordinal)
}

# Whether Version, as `docker-compose version --short` prints it, is 2 or
# later: that docker-compose prints its configuration as JSON.
function Test-ComposeVersionRenders {
  param([string]$Version)
  $major = ("$Version" -creplace '^v', '') -creplace '\..*$', ''
  return ($major -cmatch '^0*([2-9]|[1-9][0-9]+)$')
}

# Python's str.isspace, which the app's strip() trims.
function Get-ComposePySpaceChars {
  $codes = @(0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x1C, 0x1D, 0x1E, 0x1F, 0x20, 0x85, 0xA0, 0x1680) +
    @(0x2000..0x200A) + @(0x2028, 0x2029, 0x202F, 0x205F, 0x3000)
  return , [char[]]$codes
}

# Whether A and B hold the same characters. PowerShell's -ceq, -ccontains
# and switch compare strings by culture, which skips control characters, so
# a value with U+0001 inside could equal true there; the helper and the app
# compare ordinally.
function Test-ComposeSameText {
  param([string]$A, [string]$B)
  return [string]::Equals($A, $B, [StringComparison]::Ordinal)
}

# The class of a telemetry value, as the helper's Classify gives it.
function Get-ComposeKeyClass {
  param([string]$Key, [string]$Value)
  $text = $Value.Trim((Get-ComposePySpaceChars))
  if ($text -cmatch '[^\u0001-\u007f]') { return 'unreadable' }
  $text = $text.ToLowerInvariant()
  $on = [Array]::IndexOf([string[]]@('1', 'true', 'yes', 'on'), $text) -ge 0
  if (Test-ComposeSameText $Key 'DO_NOT_TRACK') {
    if ($text.Length -gt 0 -and -not (Test-ComposeSameText $text '0')) { return 'off' }
    return 'set'
  }
  if (Test-ComposeSameText $Key 'FUTURE_AGI_ANALYTICS') {
    # Opt-in: only an on value turns telemetry on.
    if ($on) { return 'set' }
    return 'off'
  }
  if ($on) { return 'off' }
  return 'set'
}

# The text of a JSON string's body (between its quotes) as Text, with Bad
# set for an escape the helper also reads as unreadable; $null for a body
# that is not valid JSON.
function ConvertFrom-ComposeJsonString {
  param([string]$Body)
  if ($Body -cmatch '[\u0000-\u001f]') { return $null }
  $out = [System.Text.StringBuilder]::new()
  $bad = $false
  $i = 0
  # Escapes are matched by character code, never by culture.
  $simple = [char[]]@([char]0x22, [char]0x5C, [char]0x2F, [char]0x6E, [char]0x72, [char]0x74)
  $decoded = [char[]]@([char]0x22, [char]0x5C, [char]0x2F, [char]10, [char]13, [char]9)
  while ($i -lt $Body.Length) {
    $c = $Body[$i]
    if ([int]$c -ne 0x5C) {
      [void]$out.Append($c)
      $i++
      continue
    }
    if ($i + 1 -ge $Body.Length) { return $null }
    $escape = [int]$Body[$i + 1]
    if ($escape -eq 0x75) {
      if ($i + 6 -gt $Body.Length) { return $null }
      $hex = $Body.Substring($i + 2, 4)
      if ($hex -cnotmatch '^[0-9A-Fa-f]{4}$') { return $null }
      [void]$out.Append([char][Convert]::ToInt32($hex, 16))
      $i += 6
      continue
    }
    $slot = [Array]::IndexOf($simple, [char]$escape)
    if ($slot -ge 0) { [void]$out.Append($decoded[$slot]) } else { $bad = $true }
    $i += 2
  }
  [pscustomobject]@{ Text = $out.ToString(); Bad = $bad }
}

# Text with every character but letters, digits and ._:/@+- as _, or - when
# empty.
function ConvertTo-ComposeWord {
  param([string]$Text)
  if (-not $Text) { return '-' }
  return ($Text -creplace '[^A-Za-z0-9._:/@+-]', '_')
}

# The record of one line of the inspect template, as the helper's
# InspectRecord gives it; $null for a line it would refuse.
function ConvertTo-ComposeInspectRecord {
  param([string]$Line)
  $text = $Line.TrimEnd([char]13)
  if ($text -cnotmatch '^( *"([^"\\]|\\.)*")+ *$') { return $null }
  $fields = @()
  foreach ($match in [regex]::Matches($text, '"((?:[^"\\]|\\.)*)"')) {
    $decoded = ConvertFrom-ComposeJsonString $match.Groups[1].Value
    if ($null -eq $decoded) { return $null }
    $fields += $decoded
  }
  if ($fields.Count -lt 3) { return $null }
  $words = @()
  foreach ($k in 0..2) {
    $field = $fields[$k]
    $plain = (-not $field.Bad) -and ($field.Text -cnotmatch '[^\u0001-\u007f]')
    if ($plain) { $words += $field.Text }
    elseif ($k -eq 1) { $words += '?' }
    else { $words += [string][char]0x1c }
  }
  $name = $words[2]
  if ($name.StartsWith('/', [StringComparison]::Ordinal)) { $name = $name.Substring(1) }
  $keys = @('absent', 'absent', 'absent')
  for ($k = 3; $k -lt $fields.Count; $k++) {
    $entry = $fields[$k].Text
    $equals = $entry.IndexOf([char]'=')
    if ($equals -lt 0) { continue }
    $slot = [array]::IndexOf($ComposeTelemetryKeys, $entry.Substring(0, $equals))
    if ($slot -lt 0) { continue }
    if ($fields[$k].Bad) {
      $keys[$slot] = 'unreadable'
    } else {
      $keys[$slot] = Get-ComposeKeyClass $ComposeTelemetryKeys[$slot] $entry.Substring($equals + 1)
    }
  }
  return "S $(ConvertTo-ComposeWord $words[0]) $(ConvertTo-ComposeWord $words[1]) 0 0 $($keys -join ' ') $(ConvertTo-ComposeWord $name)"
}

# The configuration `up` will use: `<compose> config --format json` in this
# directory and environment, COMPOSE_FILE set to Setting when one is given.
# Records (or $null), Project, and Cause saying why there are no records.
function Get-ComposeRender {
  param([string]$Setting = '')
  $result = [pscustomobject]@{ Records = $null; Project = ''; Cause = '' }
  if (-not $ComposeRenders) {
    $result.Cause = 'Compose v1 cannot print it'
    return $result
  }
  $helper = Get-ComposeStateHelper
  if ($null -eq $helper) {
    $result.Cause = 'the PowerShell helper that reads it could not be compiled'
    return $result
  }
  $result.Cause = "``$DcText config`` failed"
  $command = Get-Command $DcCmd -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($null -eq $command) { return $result }
  $arguments = (@($DcArgs) + @('config', '--format', 'json')) -join ' '
  # An empty Setting leaves the COMPOSE_FILE this session has, if any.
  $records = $helper::Render($command.Path, $arguments, (Get-Location).Path, [string]$Setting)
  if ($null -eq $records) {
    if ($helper::Cause -ceq 'parse') { $result.Cause = "the installer cannot read what ``$DcText config`` printed" }
    elseif ($helper::Cause -ceq 'name') { $result.Cause = "``$DcText config`` names no project" }
    return $result
  }
  $result.Records = [string[]]$records
  $result.Project = ([string]$records[0]) -creplace '^N ', ''
  $result.Cause = ''
  return $result
}

# The inspect template through docker itself, read as UTF-8: 'ok', then the
# records; nothing when docker fails or a line is refused. Runs only in the
# runspace Get-ComposeInventoryWithoutHelper starts, so the selected
# entries' values sit in variables no trace of the caller's runspace shows.
function Read-ComposeInventoryRecords {
  param([string[]]$Ids)
  $savedEncoding = [Console]::OutputEncoding
  $inspected = $false
  $lines = @()
  try {
    try { [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false) } catch { }
    # As Invoke-Probe in bin/install.ps1, which this runspace does not have.
    $ErrorActionPreference = 'Continue'
    $lines = @(& docker inspect --format $ComposeInspectFormat @Ids 2>$null)
    $inspected = ($LASTEXITCODE -eq 0)
  } finally {
    try { [Console]::OutputEncoding = $savedEncoding } catch { }
  }
  if (-not $inspected) { return }
  $records = @()
  foreach ($line in $lines) {
    if (-not "$line") { continue }
    $record = ConvertTo-ComposeInspectRecord ([string]$line)
    if ($null -eq $record) { return }
    $records += $record
  }
  'ok'
  $records
}

# Without the helper: Read-ComposeInventoryRecords in a new runspace, where
# Set-PSDebug set in this one does not trace, and only its records back.
# The records, or $null when docker fails, a line is refused or the runspace
# cannot run it. Nothing else the runspace reports, error text included, is
# kept, as an error could quote a line.
function Get-ComposeInventoryWithoutHelper {
  param([string[]]$Ids)
  $shell = $null
  $output = @()
  try {
    $shell = [powershell]::Create()
    [void]$shell.AddScript($ComposeInventoryScript).AddArgument($ComposeStatePath).AddArgument((Get-Location).Path).AddArgument($Ids)
    $output = @($shell.Invoke())
  } catch {
    return $null
  } finally {
    if ($null -ne $shell) { $shell.Dispose() }
  }
  if ($output.Count -eq 0 -or [string]$output[0] -cne 'ok') { return $null }
  $records = @()
  for ($i = 1; $i -lt $output.Count; $i++) { $records += [string]$output[$i] }
  return , $records
}

# Every container of Project, running or not, so orphans and the services of
# other profiles count too: Records (empty when there are none, $null when
# docker cannot list or inspect them all) and Cause.
function Get-ComposeInventory {
  param([string]$Project)
  $result = [pscustomobject]@{ Records = $null; Cause = 'docker ps failed' }
  $ids = @(Invoke-Probe { docker ps -aq --filter "label=com.docker.compose.project=$Project" } | Where-Object { "$_" })
  if ($LASTEXITCODE -ne 0) { return $result }
  $result.Cause = 'docker inspect failed'
  if ($ids.Count -eq 0) {
    $result.Records = [string[]]@()
    $result.Cause = ''
    return $result
  }
  $ids = [string[]]$ids
  foreach ($id in $ids) {
    if ($id -cnotmatch '^[0-9a-f]{12,64}$') {
      $result.Cause = 'docker ps printed an unexpected container id'
      return $result
    }
  }
  $records = $null
  $helper = Get-ComposeStateHelper
  if ($null -ne $helper) {
    $docker = Get-Command docker -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -ne $docker) {
      $arguments = 'inspect --format "' + $ComposeInspectFormat + '" ' + ($ids -join ' ')
      $records = $helper::Inspect($docker.Path, $arguments, (Get-Location).Path)
    }
  } else {
    $records = Get-ComposeInventoryWithoutHelper $ids
  }
  if ($null -eq $records -or @($records).Count -ne $ids.Count) { return $result }
  $result.Records = [string[]]@($records)
  $result.Cause = ''
  return $result
}

# Adds Word to List unless it holds it already.
function Add-ComposeWord {
  param($List, [string]$Word)
  if (-not $List.Contains($Word)) { $List.Add($Word) }
}

# Role of a service, as _compose_role in bin/lib/compose_state.sh.
function Get-ComposeRole {
  param([string]$Service, [string]$Image, [string]$Build, [bool]$Keyed)
  if (($Build -cne '1') -and (Test-ComposeImageNonSender $Image)) { return 'excluded' }
  if ((Test-ComposeServiceSender $Service) -or (Test-ComposeImageSender $Image)) { return 'sender' }
  if (Test-ComposeServiceNonSender $Service) { return 'excluded' }
  if ($Build -ceq '1' -or $Image -ceq '-') { return 'unresolved' }
  if ($Keyed) { return 'keyed' }
  return 'unchecked'
}

# The telemetry state of Records (a render or an inventory), as
# compose_state_classify in bin/lib/compose_state.sh: State (on, off or
# unknown), On, Unresolved, Containers, OffKeys, NotChecked,
# NotCheckedContainers and Cause. The state leaves out the services not
# checked, so callers name them next to it.
function Get-ComposeTelemetryState {
  param([string[]]$Records)
  $on = [System.Collections.Generic.List[string]]::new()
  $unresolved = [System.Collections.Generic.List[string]]::new()
  $containers = [System.Collections.Generic.List[string]]::new()
  $offKeys = [System.Collections.Generic.List[string]]::new()
  $notChecked = [System.Collections.Generic.List[string]]::new()
  $notCheckedContainers = [System.Collections.Generic.List[string]]::new()
  $senders = 0
  foreach ($record in @($Records)) {
    $f = @("$record" -split ' ')
    if ($f.Count -lt 9 -or $f[0] -cne 'S') { continue }
    $classes = @($f[5], $f[6], $f[7])
    $keyed = @($classes | Where-Object { $_ -cne 'absent' }).Count -gt 0
    $role = Get-ComposeRole $f[1] $f[2] $f[3] $keyed
    if ($role -ceq 'excluded') { continue }
    if ($role -ceq 'unchecked') {
      Add-ComposeWord $notChecked $f[1]
      if ($f[8] -cne '-') { Add-ComposeWord $notCheckedContainers $f[8] }
      continue
    }
    $senders++
    $key = $null
    for ($k = 0; $k -lt 3; $k++) {
      if ($classes[$k] -ceq 'off') { $key = $ComposeTelemetryKeys[$k]; break }
    }
    if ($key) {
      Add-ComposeWord $offKeys $key
      continue
    }
    if (($classes -ccontains 'unreadable') -or $f[4] -ceq '1' -or $role -ceq 'unresolved') {
      Add-ComposeWord $unresolved $f[1]
    } elseif ($f[6] -ceq 'absent') {
      # Opt-in: without FUTURE_AGI_ANALYTICS the app sends nothing.
      Add-ComposeWord $offKeys 'FUTURE_AGI_ANALYTICS'
      continue
    } else {
      Add-ComposeWord $on $f[1]
    }
    if ($f[8] -cne '-') { Add-ComposeWord $containers $f[8] }
  }
  $state = 'unknown'
  $cause = ''
  if ($on.Count -gt 0) {
    $state = 'on'
  } elseif ($unresolved.Count -gt 0) {
    $cause = ($unresolved -join ', ') + ' not confirmed off'
  } elseif ($senders -eq 0) {
    $cause = 'no service that sends telemetry'
  } else {
    $state = 'off'
  }
  [pscustomobject]@{
    State = $state
    On = $on.ToArray()
    Unresolved = $unresolved.ToArray()
    Containers = $containers.ToArray()
    OffKeys = $offKeys.ToArray()
    NotChecked = $notChecked.ToArray()
    NotCheckedContainers = $notCheckedContainers.ToArray()
    Cause = $cause
  }
}

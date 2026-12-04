# Lists the Claude desktop app's Code sessions as JSON for the claude-sessions mod.
# Session files are large (~400 KB), so their few fields are cached by size and time.
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
Add-Type -AssemblyName System.Web.Extensions
$ser = New-Object System.Web.Script.Serialization.JavaScriptSerializer
$ser.MaxJsonLength = [int]::MaxValue

$roots = @(Get-ChildItem "$env:LOCALAPPDATA\Claude-Data\claude_*\claude-code-sessions" -Directory -ErrorAction SilentlyContinue | ForEach-Object FullName)
$cacheDir = Join-Path $env:LOCALAPPDATA 'herdr-claude-sessions'
$cacheFile = Join-Path $cacheDir 'cache.json'

$cache = @{}
if (Test-Path $cacheFile) {
  try {
    $old = $ser.DeserializeObject([IO.File]::ReadAllText($cacheFile))
    foreach ($k in $old.Keys) { $cache[$k] = $old[$k] }
  } catch {}
}

$fresh = @{}
$dirty = $false
foreach ($root in $roots) {
  foreach ($f in Get-ChildItem "$root\*\*\local_*.json" -File) {
    $stamp = '{0}-{1}' -f $f.LastWriteTimeUtc.Ticks, $f.Length
    $hit = $cache[$f.FullName]
    if ($hit -and $hit['stamp'] -eq $stamp) { $fresh[$f.FullName] = $hit; continue }
    try { $o = $ser.DeserializeObject([IO.File]::ReadAllText($f.FullName)) } catch { continue }
    $fresh[$f.FullName] = @{
      stamp    = $stamp
      id       = $o['sessionId']
      cli      = $o['cliSessionId']
      title    = $o['title']
      cwd      = $o['cwd']
      last     = $o['lastActivityAt']
      created  = $o['createdAt']
      archived = [bool]$o['isArchived']
      turns    = $o['completedTurns']
      model    = $o['model']
      effort   = $o['effort']
      perm     = $o['permissionMode']
    }
    $dirty = $true
  }
}
if ($dirty -or $fresh.Count -ne $cache.Count) {
  New-Item -ItemType Directory -Force $cacheDir | Out-Null
  [IO.File]::WriteAllText($cacheFile, $ser.Serialize($fresh))
}

# Transcripts the CLI can resume (any account resumes one by its path), in every account's folder
# (.claude and each claudeN.cmd's CLAUDE_CONFIG_DIR). One session can have several copies: the app
# moved its work folder from AppData\Roaming\Claude to Local\Claude-Data, and folders were copied
# between accounts. A copy's write time says little: one session's old Roaming copy got three
# records and no answer, so it was the newest file though the real work is only in the Local one.
# So each transcript is read from its end (cached by size and time) for when Claude last answered
# and the folder it last ran in. The copy to open has the latest answer, then is the biggest, then
# has its folder still there. A session's last activity is that answer, not the file's write time.
$configs = @("$env:USERPROFILE\.claude")
foreach ($w in Get-ChildItem "$env:USERPROFILE\.local\bin\claude*.cmd" -ErrorAction SilentlyContinue) {
  $m = [regex]::Match([IO.File]::ReadAllText($w.FullName), 'CLAUDE_CONFIG_DIR=([^"\r\n]+)')
  if ($m.Success) { $configs += [Environment]::ExpandEnvironmentVariables($m.Groups[1].Value) }
}
$copies = New-Object 'System.Collections.Generic.Dictionary[string,object]'
foreach ($c in ($configs | Select-Object -Unique)) {
  foreach ($p in Get-ChildItem "$c\projects\*\*.jsonl" -File -ErrorAction SilentlyContinue) {
    if (-not $copies.ContainsKey($p.BaseName)) { $copies[$p.BaseName] = New-Object 'System.Collections.Generic.List[object]' }
    $copies[$p.BaseName].Add($p)
  }
}

$factsFile = Join-Path $cacheDir 'transcripts.json'
$factsCache = @{}
if (Test-Path $factsFile) {
  try { $old = $ser.DeserializeObject([IO.File]::ReadAllText($factsFile)); foreach ($k in $old.Keys) { $factsCache[$k] = $old[$k] } } catch {}
}
$factsFresh = @{}
function Ms($iso) { if ($iso) { [double]([DateTimeOffset]::Parse([string]$iso)).ToUnixTimeMilliseconds() } else { 0 } }
# The end of a transcript: when Claude last answered (asst, ms), when someone last wrote to it (conv:
# the last prompt or answer) and the folder of its last record that names one (cwd). Records are
# parsed, not just searched, since a tool result can quote another transcript's lines. Reads 4 MB
# from the end, then 32, then 128 when no answer is in there.
function Get-Facts($file) {
  $stamp = '{0}-{1}' -f $file.LastWriteTimeUtc.Ticks, $file.Length
  $hit = $factsCache[$file.FullName]
  if ($hit -and $hit['stamp'] -eq $stamp) { $script:factsFresh[$file.FullName] = $hit; return $hit }
  $asst = 0; $conv = 0; $cwd = $null
  foreach ($span in 4MB, 32MB, 128MB) {
    $fs = [IO.File]::Open($file.FullName, 'Open', 'Read', 'ReadWrite, Delete')
    try {
      $start = [Math]::Max([long]0, $fs.Length - $span)
      [void]$fs.Seek($start, 'Begin')
      $buf = New-Object byte[] ($fs.Length - $start)
      $got = 0
      while ($got -lt $buf.Length) { $n = $fs.Read($buf, $got, $buf.Length - $got); if ($n -le 0) { break }; $got += $n }
    } finally { $fs.Dispose() }
    $lines = [Text.Encoding]::UTF8.GetString($buf, 0, $got).Split("`n")
    $first = if ($start -gt 0) { 1 } else { 0 }  # a cut first line is skipped
    for ($i = $lines.Count - 1; $i -ge $first; $i--) {
      $l = $lines[$i]
      if (-not ($l.Contains('"cwd":"') -or $l.Contains('"type":"assistant"') -or $l.Contains('"type":"user"'))) { continue }
      try { $r = $ser.DeserializeObject($l) } catch { continue }
      if ($r -isnot [System.Collections.IDictionary]) { continue }
      if (-not $cwd -and $r['cwd']) { $cwd = [string]$r['cwd'] }
      $kind = [string]$r['type']
      $said = $kind -eq 'assistant'
      if ($kind -eq 'user' -and -not $r['isMeta']) {
        $c = if ($r['message'] -is [System.Collections.IDictionary]) { $r['message']['content'] } else { $null }
        $said = -not ($c -is [array] -and @($c | Where-Object { $_ -is [System.Collections.IDictionary] -and $_['type'] -eq 'tool_result' }).Count)
      }
      if ($said) {
        $at = Ms $r['timestamp']
        if (-not $conv) { $conv = $at }
        if ($kind -eq 'assistant' -and -not $asst) { $asst = $at }
      }
      if ($asst -and $cwd) { break }
    }
    if ($asst -or $start -eq 0) { break }
  }
  $f = @{ stamp = $stamp; asst = $asst; conv = $conv; cwd = $cwd }
  $script:factsFresh[$file.FullName] = $f
  $script:factsDirty = $true
  return $f
}
$factsDirty = $false
# The copy to open for a session id: { path, last (its last answer, else its last prompt; ms), cwd },
# or $null when it has no transcript.
function Find-Transcript($sid) {
  if (-not $copies.ContainsKey($sid)) { return $null }
  $best = $null; $bestKey = $null
  foreach ($p in $copies[$sid]) {
    $f = Get-Facts $p
    $key = @([double]$f['asst'], [double]$p.Length, [double][int][bool]($f['cwd'] -and (Test-Path -LiteralPath $f['cwd'])))
    $better = $null -eq $best
    if (-not $better) { for ($i = 0; $i -lt 3; $i++) { if ($key[$i] -ne $bestKey[$i]) { $better = $key[$i] -gt $bestKey[$i]; break } } }
    if ($better) {
      $last = if ($f['asst']) { [double]$f['asst'] } else { [double]$f['conv'] }
      $best = @{ path = $p.FullName; last = $last; cwd = $f['cwd'] }; $bestKey = $key
    }
  }
  return $best
}
$desktop = New-Object 'System.Collections.Generic.HashSet[string]'
foreach ($p in Get-CimInstance Win32_Process -Filter "Name='claude.exe'") {
  $cmd = [string]$p.CommandLine
  if ($cmd -notlike '*Claude-Data*') { continue }
  if ($cmd -match '--resume[= ]"?([0-9a-fA-F-]{36})') { [void]$desktop.Add($Matches[1]) }
}

# Plain .NET collections only: the serializer can't follow PowerShell's wrapped objects.
$list = New-Object 'System.Collections.Generic.List[object]'
foreach ($s in $fresh.Values) {
  if (-not $s['cli']) { continue }
  $d = New-Object 'System.Collections.Generic.Dictionary[string,object]'
  foreach ($k in 'id', 'cli', 'title', 'cwd', 'last', 'created', 'archived', 'turns', 'model', 'effort', 'perm') { $d[$k] = $s[$k] }
  $d['path'] = $null
  $t = Find-Transcript ([string]$s['cli'])
  if ($t) {
    $d['path'] = $t['path']
    # carried on in a Herdr tab after the app last saw it
    if ($t['last'] -gt [double]$d['last']) { $d['last'] = $t['last'] }
  }
  $d['resumable'] = $null -ne $d['path']
  $d['folder'] = [bool]($s['cwd'] -and (Test-Path -LiteralPath $s['cwd']))
  $d['desktop'] = $desktop.Contains([string]$s['cli'])
  $d['origin'] = 'desktop'
  $list.Add($d)
}

# Pairs with Codex threads (session-menu\bridge.py). A Claude session a move from Codex made
# isn't the desktop app's, so it joins the list from here once its transcript exists.
$known = @{}
foreach ($d in $list) { $known[[string]$d['cli']] = $d }
$linksFile = Join-Path $env:LOCALAPPDATA 'herdr-sessions\links.json'
$links = @()
if (Test-Path $linksFile) { try { $links = @($ser.DeserializeObject([IO.File]::ReadAllText($linksFile))['links']) } catch {} }
foreach ($l in $links) {
  $c = $l['claude']
  if (-not $c -or -not $c['session']) { continue }
  $sid = [string]$c['session']
  # ::new, not New-Object: New-Object's result is PowerShell-wrapped, and stored through an index
  # (['link'] = $pair) it stays wrapped, so Serialize fails on it (2026-11-20, a Codex → Claude move).
  $pair = [System.Collections.Generic.Dictionary[string,object]]::new()
  $pair['thread'] = [string]$l['codex']['thread']; $pair['title'] = [string]$l['title']
  if ($known.ContainsKey($sid)) { $known[$sid]['link'] = $pair; continue }
  $path = $null
  $t = Find-Transcript $sid
  if ($c['path'] -and (Test-Path -LiteralPath ([string]$c['path']))) { $path = [string]$c['path'] }
  elseif ($t) { $path = $t['path'] }
  elseif ($c['config']) {
    $hit = Get-ChildItem "$([string]$c['config'])\projects\*\$sid.jsonl" -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($hit) { $path = [string]$hit.FullName }
  }
  if (-not $path) { continue }
  $d = New-Object 'System.Collections.Generic.Dictionary[string,object]'
  $d['id'] = $null; $d['cli'] = $sid; $d['title'] = [string]$l['title']; $d['cwd'] = [string]$l['cwd']
  $d['last'] = if ($t -and $t['path'] -eq $path -and $t['last']) { $t['last'] } else { [double]([DateTimeOffset](Get-Item -LiteralPath $path).LastWriteTimeUtc).ToUnixTimeMilliseconds() }
  $d['created'] = $l['created']; $d['archived'] = $false; $d['turns'] = $null
  $d['model'] = $null; $d['effort'] = $null; $d['perm'] = $null
  $d['path'] = $path; $d['resumable'] = $true
  $d['folder'] = [bool]($d['cwd'] -and (Test-Path -LiteralPath $d['cwd']))
  $d['desktop'] = $false; $d['origin'] = 'herdr'; $d['link'] = $pair
  $list.Add($d)
}
# Sessions forked in Herdr tabs from the ones above, and CLI sessions made outside Herdr and
# reopened in a tab: herdr-sessions\list.py finds them and writes derived.json. Sessions started
# new in Herdr stay in the Herdr sessions panel.
$derivedFile = Join-Path $env:LOCALAPPDATA 'herdr-sessions\derived.json'
$derived = @()
if (Test-Path $derivedFile) { try { $derived = @($ser.DeserializeObject([IO.File]::ReadAllText($derivedFile))['derived']) } catch {} }
foreach ($r in $derived) {
  if ($r['kind'] -ne 'claude') { continue }
  $sid = [string]$r['id']
  if ($known.ContainsKey($sid) -or -not $r['path'] -or -not (Test-Path -LiteralPath ([string]$r['path']))) { continue }
  $d = New-Object 'System.Collections.Generic.Dictionary[string,object]'
  $d['id'] = $null; $d['cli'] = $sid; $d['title'] = [string]$r['title']; $d['cwd'] = [string]$r['cwd']
  $d['last'] = [double]$r['last']; $d['created'] = $r['first_seen']; $d['archived'] = $false; $d['turns'] = $null
  $d['model'] = $null; $d['effort'] = $null; $d['perm'] = $r['perm']
  $d['path'] = [string]$r['path']; $d['resumable'] = $true
  $d['folder'] = [bool]($d['cwd'] -and (Test-Path -LiteralPath $d['cwd']))
  $d['desktop'] = $false; $d['origin'] = 'derived'; $d['how'] = [string]$r['how']; $d['parent'] = [string]$r['parent_title']; $d['account'] = [string]$r['account']
  $d['terminal'] = $r['terminal']; $d['current'] = [bool]$r['current']
  $list.Add($d)
  $known[$sid] = $d
}
$list.Sort([Comparison[object]] { param($a, $b) ([double]$b['last']).CompareTo([double]$a['last']) })
if ($factsDirty -or $factsFresh.Count -ne $factsCache.Count) {
  New-Item -ItemType Directory -Force $cacheDir | Out-Null
  [IO.File]::WriteAllText($factsFile, $ser.Serialize($factsFresh))
}

# Accounts: this one, and each ~/.local/bin/claudeN.cmd that points CLAUDE_CONFIG_DIR elsewhere.
function Email($file) {
  if (-not (Test-Path $file)) { return $null }
  $m = [regex]::Match([IO.File]::ReadAllText($file), '"emailAddress"\s*:\s*"([^"]+)"')
  if ($m.Success) { $m.Groups[1].Value } else { $null }
}
$accounts = New-Object 'System.Collections.Generic.List[object]'
$main = New-Object 'System.Collections.Generic.Dictionary[string,object]'
$main['name'] = 'claude'; $main['cmd'] = 'claude'; $main['main'] = $true; $main['email'] = [string](Email "$env:USERPROFILE\.claude.json")
$main['config'] = "$env:USERPROFILE\.claude"
# Each account's default model (settings.json), for the pane headers.
function Model($folder) {
  $file = Join-Path $folder 'settings.json'
  if (-not (Test-Path $file)) { return '' }
  try { [string]($ser.DeserializeObject([IO.File]::ReadAllText($file))['model']) } catch { '' }
}
$main['model'] = Model $main['config']
$accounts.Add($main)
foreach ($w in Get-ChildItem "$env:USERPROFILE\.local\bin\claude*.cmd" -ErrorAction SilentlyContinue | Sort-Object Name) {
  $m = [regex]::Match([IO.File]::ReadAllText($w.FullName), 'CLAUDE_CONFIG_DIR=([^"\r\n]+)')
  if (-not $m.Success) { continue }
  $a = New-Object 'System.Collections.Generic.Dictionary[string,object]'
  $a['name'] = [string]$w.BaseName; $a['cmd'] = [string]$w.BaseName; $a['main'] = $false
  $a['config'] = [string][Environment]::ExpandEnvironmentVariables($m.Groups[1].Value)
  $a['email'] = [string](Email (Join-Path $a['config'] '.claude.json'))
  $a['model'] = Model $a['config']
  $accounts.Add($a)
}

$out = New-Object 'System.Collections.Generic.Dictionary[string,object]'
$out['roots'] = [string[]]$roots
$out['accounts'] = $accounts.ToArray()
$out['sessions'] = $list.ToArray()
$json = $ser.Serialize($out)
# The session-search mod reads the last list from here.
$store = Join-Path $env:LOCALAPPDATA 'herdr-sessions'
New-Item -ItemType Directory -Force $store | Out-Null
[IO.File]::WriteAllText((Join-Path $store 'claude-list.json'), $json, (New-Object System.Text.UTF8Encoding $false))
[Console]::Out.Write($json)

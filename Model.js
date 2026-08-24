// Pure helpers shared by BarWidget.qml and Panel.qml. No Qt types in here so
// everything stays trivially testable and reusable.

var STATUS_ORDER = ["error", "failed", "warning", "running", "pending", "canceled", "unknown", "success"]

// Nerd Font glyphs (classic Font Awesome range, present in every Nerd Font —
// the same range caniworknow uses). One per normalized status.
var GLYPHS = {
  success: "",   // check
  failed: "",    // times
  warning: "",   // exclamation-triangle
  running: "",   // arrows-rotate
  pending: "",   // clock
  canceled: "",  // ban
  unknown: "",   // question
  error: ""      // broken chain: the collector could not fetch
}

var STATUS_WORDS = {
  success: "GREEN",
  failed: "FAILED",
  warning: "ATTENTION",
  running: "RUNNING",
  pending: "QUEUED",
  canceled: "CANCELED",
  unknown: "UNKNOWN",
  error: "ERROR"
}

// Mirrors the caps in collect.py. Denominated in characters here rather than
// bytes: the shell only needs the display bound, the collector owns the byte
// accounting. Re-applied on this side because the shell outlives every
// collector run and must not depend on which collector wrote the snapshot.
var MAX_ROWS = 200
var MAX_LABEL_CHARS = 120
var MAX_DETAIL_CHARS = 240
var MAX_BRANCH_CHARS = 120
var MAX_ID_CHARS = 200
var MAX_PROVIDER_CHARS = 64
var MAX_URL_CHARS = 1024
var MAX_HINT_CHARS = 400
var MAX_PATH_CHARS = 1024        // no collector counterpart: configPath is local
var MAX_CLEAN_INPUT_CHARS = 8192
var MAX_EPOCH_SEC = 4102444800  // 2100-01-01

// One line, at most `limit` characters. The panel renders these as
// Text.PlainText, which disables markup but not line breaks, so flattening
// whitespace is what keeps a remote name from growing its row. The collector
// already does this in bytes; repeating it here costs nothing and means a
// stale or hand-written snapshot cannot reach the panel unbounded.
// Only the first MAX_CLEAN_INPUT_CHARS are looked at: this runs on the GUI
// thread, and collapsing a whole 256 KiB value to keep 240 characters of it
// would stall the bar for milliseconds.
function cleanText(value, limit) {
  if (value === undefined || value === null) return ""
  var text = String(value).substring(0, MAX_CLEAN_INPUT_CHARS).replace(/\s+/g, " ").trim()
  return text.length <= limit ? text : text.substring(0, limit - 1) + "…"
}

// The only URL the panel may hand to omarchy-launch-browser, or "". That
// launcher forwards its argument to the browser as argv, so anything else is
// either a scheme it would open as written ("javascript:", "file:", "data:")
// or, with a leading "-", a browser flag. Requiring http(s) answers both.
function safeUrl(value) {
  if (value === undefined || value === null) return ""
  var text = String(value)
  // Length is a reject, not a truncate: a cut URL is a different URL, and
  // shortening one would quietly point the click somewhere else.
  if (text.length > MAX_URL_CHARS) return ""
  return /^https?:\/\/[^\s\/][^\s]*$/i.test(text) ? text : ""
}

// A finishedAt the panel can do arithmetic on, or null.
function epochSeconds(value) {
  if (typeof value !== "number" || !isFinite(value)) return null
  if (value <= 0 || value >= MAX_EPOCH_SEC) return null
  return Math.floor(value)
}

// Rebuilt from exactly the nine documented keys, so nothing a provider
// invented rides along into the object the shell holds for the session.
function normalizeRow(row) {
  var status = String(row.status || "unknown")
  if (STATUS_ORDER.indexOf(status) < 0) status = "unknown"
  return {
    id: cleanText(row.id, MAX_ID_CHARS),
    provider: cleanText(row.provider || "?", MAX_PROVIDER_CHARS),
    label: cleanText(row.label, MAX_LABEL_CHARS),
    status: status,
    detail: cleanText(row.detail, MAX_DETAIL_CHARS),
    branch: cleanText(row.branch, MAX_BRANCH_CHARS),
    url: safeUrl(row.url),
    finishedAt: epochSeconds(row.finishedAt),
    error: row.error ? cleanText(row.error, MAX_DETAIL_CHARS) : null
  }
}

function fileUrlToPath(url) {
  var s = String(url || "")
  if (s.indexOf("file://") === 0) s = s.substring(7)
  try {
    return decodeURIComponent(s)
  } catch (e) {
    return s
  }
}

function emptySnapshot() {
  return { ok: false, generatedAt: 0, configPath: "", configHint: "", providers: [], pollIntervalSec: 0, sources: [] }
}

// The tick the config file asks for. 0 means "no opinion": the widget then
// falls back to its own refreshIntervalSec setting.
function pollInterval(value) {
  var seconds = parseInt(value, 10)
  if (!isFinite(seconds) || seconds <= 0) return 0
  return Math.max(15, Math.min(3600, seconds))
}

function parseSnapshot(raw) {
  var text = String(raw || "").replace(/^\s+|\s+$/g, "")
  if (!text) return null
  try {
    var data = JSON.parse(text)
    if (!data || typeof data !== "object") return null
    if (!Array.isArray(data.sources)) data.sources = []
    data.sources = data.sources
      .filter(function(row) { return row && typeof row === "object" })
      .slice(0, MAX_ROWS)
      .map(normalizeRow)
    data.configHint = cleanText(data.configHint, MAX_HINT_CHARS)
    // Not cleanText: configPath is a filesystem path, and collapsing a run of
    // spaces inside one would point the editor somewhere else.
    data.configPath = typeof data.configPath === "string"
      ? data.configPath.substring(0, MAX_PATH_CHARS)
      : ""
    data.pollIntervalSec = pollInterval(data.pollIntervalSec)
    return data
  } catch (e) {
    return null
  }
}

function counts(sources) {
  var result = { total: 0 }
  var i
  for (i = 0; i < STATUS_ORDER.length; i++) result[STATUS_ORDER[i]] = 0
  var list = sources || []
  for (i = 0; i < list.length; i++) {
    var status = String(list[i].status || "unknown")
    if (result[status] === undefined) status = "unknown"
    result[status]++
    result.total++
  }
  result.broken = result.failed + result.error
  return result
}

// The one status the bar summarizes everything into: worst first.
function verdict(sources) {
  var c = counts(sources)
  if (c.total === 0) return "unknown"
  if (c.broken > 0) return "failed"
  if (c.warning > 0) return "warning"
  if (c.running > 0) return "running"
  if (c.pending > 0) return "pending"
  if (c.success > 0) return "success"
  return "unknown"
}

function glyph(status) {
  return GLYPHS[status] || GLYPHS.unknown
}

function statusWord(status) {
  return STATUS_WORDS[status] || STATUS_WORDS.unknown
}

function alarming(sources) {
  return counts(sources).broken > 0
}

// What the bar button shows, per the barStyle setting. Everything this returns
// is a glyph or an integer, never row text: the shell's WidgetButton label has
// no elide and its implicitWidth tracks the string, so a remote value here
// would stretch the bar itself.
//   Icon:   just the verdict glyph
//   Counts: a glyph+count pair per bucket that has members
//   Auto:   the verdict glyph, plus a count when something is broken,
//           needs attention, or is running
function barText(sources, style) {
  var c = counts(sources)
  var v = verdict(sources)
  if (style === "Icon" || c.total === 0) return glyph(v)
  if (style === "Counts") {
    var pieces = []
    if (c.success > 0) pieces.push(glyph("success") + " " + c.success)
    if (c.broken > 0) pieces.push(glyph("failed") + " " + c.broken)
    if (c.warning > 0) pieces.push(glyph("warning") + " " + c.warning)
    if (c.running > 0) pieces.push(glyph("running") + " " + c.running)
    if (c.pending > 0) pieces.push(glyph("pending") + " " + c.pending)
    if (c.canceled + c.unknown > 0) pieces.push(glyph("unknown") + " " + (c.canceled + c.unknown))
    return pieces.join("  ")
  }
  if (v === "failed") return glyph(v) + " " + c.broken
  if (v === "warning") return glyph(v) + " " + c.warning
  if (v === "running") return glyph(v) + " " + c.running
  return glyph(v)
}

// One line per glyph on a vertical bar.
function verticalLines(sources) {
  var c = counts(sources)
  var v = verdict(sources)
  var lines = [glyph(v)]
  if (v === "failed" && c.broken > 0) lines.push(String(c.broken))
  else if (v === "warning" && c.warning > 0) lines.push(String(c.warning))
  else if (v === "running" && c.running > 0) lines.push(String(c.running))
  return lines
}

function verdictTitle(sources, configHint) {
  var c = counts(sources)
  if (c.total === 0) return configHint ? "Not configured yet" : "Waiting for the first check…"
  if (c.broken > 0) return c.broken + " of " + c.total + " " + (c.broken === 1 ? "pipeline is" : "pipelines are") + " red"
  if (c.warning > 0) return c.warning + " " + (c.warning === 1 ? "pipeline needs" : "pipelines need") + " attention"
  if (c.running > 0) return c.running + " " + (c.running === 1 ? "pipeline" : "pipelines") + " running"
  if (c.pending > 0) return "Waiting on " + c.pending + " queued " + (c.pending === 1 ? "pipeline" : "pipelines")
  if (c.success === c.total) return "Everything is green"
  return "No recent runs"
}

function relativeTime(epoch, nowMs) {
  var seconds = Number(epoch)
  if (!isFinite(seconds) || seconds <= 0) return ""
  var delta = Math.max(0, Math.floor(nowMs / 1000) - seconds)
  if (delta < 60) return "just now"
  if (delta < 3600) return Math.floor(delta / 60) + " min ago"
  if (delta < 172800) {
    var hours = Math.floor(delta / 3600)
    return hours + (hours === 1 ? " hour ago" : " hours ago")
  }
  return Math.floor(delta / 86400) + " days ago"
}

// The caption under a row's label: "5 min ago · CI #7".
function rowMeta(row, nowMs) {
  var pieces = []
  var age = relativeTime(row.finishedAt, nowMs)
  if (age) pieces.push(age)
  if (row.detail) pieces.push(String(row.detail))
  return pieces.join(" · ")
}

function firstBroken(sources) {
  var list = sources || []
  for (var i = 0; i < list.length; i++) {
    var status = String(list[i].status || "")
    if ((status === "failed" || status === "error") && list[i].url) return list[i]
  }
  return null
}

// Messages worth a desktop notification: rows that transitioned into
// failed/error since the previous snapshot, plus one recovery message when
// the board goes back to all-green. The first snapshot after a shell start
// is silent (there is no previous state to compare against).
function transitionMessages(previousSources, nextSources) {
  if (!previousSources || previousSources.length === 0) return []
  var before = {}
  var i
  for (i = 0; i < previousSources.length; i++)
    before[String(previousSources[i].id)] = String(previousSources[i].status || "")
  var messages = []
  var list = nextSources || []
  for (i = 0; i < list.length; i++) {
    var row = list[i]
    var now = String(row.status || "")
    var was = before[String(row.id)]
    if (now !== "failed" && now !== "error") continue
    if (was === undefined || was === now) continue
    if (was === "failed" || was === "error") continue
    messages.push(String(row.label || row.id) + (now === "error" ? " could not be checked" : " went red"))
  }
  if (alarming(previousSources) && !alarming(list) && counts(list).success > 0 && counts(list).total > 0)
    messages.push("Everything is green again")
  return messages
}

// Sanity checks for Model.js (plain assertions, no framework):
//   node tests/model_check.js
// Model.js is written in the QML JS dialect (no imports/exports), so it is
// evaluated into a plain object here.

const fs = require("fs")
const path = require("path")
const assert = require("assert")

const source = fs.readFileSync(path.join(__dirname, "..", "Model.js"), "utf8")
const Model = new Function(source + `
  ; return { parseSnapshot, counts, verdict, glyph, statusWord, alarming,
             barText, verticalLines, verdictTitle, relativeTime,
             rowMeta, firstBroken, transitionMessages, emptySnapshot,
             fileUrlToPath, cleanText, safeUrl, normalizeRow,
             MAX_ROWS, MAX_DETAIL_CHARS, MAX_LABEL_CHARS }
`)()

const row = (id, status, extra) => Object.assign({ id, status, label: id, url: "https://x/" + id }, extra || {})

// verdict: worst status wins, error counts as broken
assert.strictEqual(Model.verdict([]), "unknown")
assert.strictEqual(Model.verdict([row("a", "success")]), "success")
assert.strictEqual(Model.verdict([row("a", "success"), row("b", "failed")]), "failed")
assert.strictEqual(Model.verdict([row("a", "success"), row("b", "error")]), "failed")
assert.strictEqual(Model.verdict([row("a", "warning"), row("b", "running")]), "warning")
assert.strictEqual(Model.verdict([row("a", "running"), row("b", "pending")]), "running")
assert.strictEqual(Model.verdict([row("a", "canceled"), row("b", "unknown")]), "unknown")

// counts
const c = Model.counts([row("a", "success"), row("b", "failed"), row("c", "error"), row("d", "made-up")])
assert.strictEqual(c.total, 4)
assert.strictEqual(c.broken, 2)
assert.strictEqual(c.unknown, 1)

// barText
assert.strictEqual(Model.barText([row("a", "success")], "Auto"), Model.glyph("success"))
assert.strictEqual(Model.barText([row("a", "failed"), row("b", "error")], "Auto"), Model.glyph("failed") + " 2")
assert.strictEqual(Model.barText([row("a", "failed")], "Icon"), Model.glyph("failed"))
assert.ok(Model.barText([row("a", "success"), row("b", "failed")], "Counts").includes("1"))
assert.strictEqual(Model.barText([], "Counts"), Model.glyph("unknown"))
assert.deepStrictEqual(Model.verticalLines([row("a", "failed"), row("b", "failed")]), [Model.glyph("failed"), "2"])

// titles
assert.strictEqual(Model.verdictTitle([row("a", "success")]), "Everything is green")
assert.strictEqual(Model.verdictTitle([row("a", "failed"), row("b", "success")]), "1 of 2 pipeline is red")
assert.strictEqual(Model.verdictTitle([], "hint"), "Not configured yet")

// relative time
const now = 1000000000 * 1000
assert.strictEqual(Model.relativeTime(1000000000 - 30, now), "just now")
assert.strictEqual(Model.relativeTime(1000000000 - 120, now), "2 min ago")
assert.strictEqual(Model.relativeTime(1000000000 - 7200, now), "2 hours ago")
assert.strictEqual(Model.relativeTime(1000000000 - 3 * 86400, now), "3 days ago")
assert.strictEqual(Model.relativeTime(null, now), "")

// row meta
assert.strictEqual(
  Model.rowMeta({ finishedAt: 1000000000 - 120, detail: "CI #7" }, now),
  "2 min ago · CI #7")
assert.strictEqual(Model.rowMeta({}, now), "")   // a sparse row has no caption

// firstBroken skips rows without a url
assert.strictEqual(Model.firstBroken([row("a", "success"), { id: "b", status: "failed" }, row("c", "error")]).id, "c")
assert.strictEqual(Model.firstBroken([row("a", "success")]), null)

// transitions: silent on first snapshot, notify on new reds + recovery
assert.deepStrictEqual(Model.transitionMessages([], [row("a", "failed")]), [])
assert.deepStrictEqual(
  Model.transitionMessages([row("a", "success")], [row("a", "failed")]),
  ["a went red"])
assert.deepStrictEqual(
  Model.transitionMessages([row("a", "failed")], [row("a", "failed")]), [])
assert.deepStrictEqual(
  Model.transitionMessages([row("a", "success")], [row("a", "success"), row("b", "failed")]),
  [])  // a row seen for the first time is not a transition
assert.deepStrictEqual(
  Model.transitionMessages([row("a", "failed")], [row("a", "success")]),
  ["Everything is green again"])
assert.deepStrictEqual(
  Model.transitionMessages([row("a", "success")], [row("a", "error")]),
  ["a could not be checked"])

// parsing
assert.strictEqual(Model.parseSnapshot("not json"), null)
assert.strictEqual(Model.parseSnapshot(""), null)
const parsed = Model.parseSnapshot('{"sources": [{"id": "a"}, null, "junk"], "generatedAt": 5}')
assert.strictEqual(parsed.sources.length, 1)
assert.strictEqual(parsed.configHint, "")
assert.strictEqual(Model.fileUrlToPath("file:///a%20b/c.py"), "/a b/c.py")

// cleanText: one line, no control or format characters, capped
assert.strictEqual(Model.cleanText("a\nb\tc", 100), "a b c")
assert.strictEqual(Model.cleanText("a\u{1f600}b", 100), "a\u{1f600}b")  // astral kept
assert.strictEqual(Model.cleanText("  padded  ", 100), "padded")
assert.strictEqual(Model.cleanText(undefined, 100), "")
assert.strictEqual(Model.cleanText(0, 100), "0")
assert.strictEqual(Model.cleanText("x".repeat(500), 20).length, 20)
assert.ok(Model.cleanText("x".repeat(500), 20).endsWith("…"))

// safeUrl is the gate before omarchy-launch-browser: http(s) only, and a
// too-long url is rejected rather than cut into a different one
assert.strictEqual(Model.safeUrl("https://github.com/o/r/actions/runs/7"),
  "https://github.com/o/r/actions/runs/7")
assert.strictEqual(Model.safeUrl("http://jenkins.internal:8080/job/b/12/"),
  "http://jenkins.internal:8080/job/b/12/")
for (const bad of ["javascript:alert(1)", "file:///etc/passwd", "data:text/html,x",
                   "//evil.example/x", "--app=https://evil.example", "-remote-tab",
                   "ftp://example.com/x", "http:///no-host", "example.com/x",
                   "", null, undefined])
  assert.strictEqual(Model.safeUrl(bad), "", "expected " + bad + " to be rejected")
assert.strictEqual(Model.safeUrl("https://x/" + "a".repeat(5000)), "")

// normalizeRow: capped fields, fixed key set, hostile url and timestamp gone
const hostile = Model.normalizeRow({
  id: "i".repeat(500), provider: "p", label: "L".repeat(500),
  status: "purple", detail: "d".repeat(500) + "\nsecond", branch: "b".repeat(500),
  url: "javascript:alert(1)", finishedAt: "whenever", error: "e".repeat(500),
  extra: "sneaky"
})
assert.deepStrictEqual(Object.keys(hostile).sort(),
  ["branch", "detail", "error", "finishedAt", "id", "label", "provider", "status", "url"])
assert.strictEqual(hostile.status, "unknown")
assert.strictEqual(hostile.url, "")
assert.strictEqual(hostile.finishedAt, null)
assert.ok(hostile.detail.length <= Model.MAX_DETAIL_CHARS)
assert.ok(!hostile.detail.includes("\n"))
assert.strictEqual(Model.normalizeRow({ finishedAt: 1755549000 }).finishedAt, 1755549000)
assert.strictEqual(Model.normalizeRow({ finishedAt: true }).finishedAt, null)
assert.strictEqual(Model.normalizeRow({ finishedAt: Infinity }).finishedAt, null)

// parseSnapshot normalizes every row and caps how many it keeps
const dirty = Model.parseSnapshot(JSON.stringify({
  configHint: "h".repeat(5000) + "\nmore",
  sources: Array.from({ length: Model.MAX_ROWS + 20 }, (_, i) => ({
    id: "r" + i, status: "failed", label: "L".repeat(500),
    url: i === 0 ? "javascript:alert(1)" : "https://x/" + i
  }))
}))
assert.strictEqual(dirty.sources.length, Model.MAX_ROWS)
assert.ok(dirty.sources[0].label.length <= Model.MAX_LABEL_CHARS)
assert.strictEqual(dirty.sources[0].url, "")
assert.strictEqual(dirty.sources[1].url, "https://x/1")
assert.ok(!dirty.configHint.includes("\n"))

// firstBroken skips the row whose url normalizeRow rejected. The invariant
// lives in normalizeRow, so this is asserted on parseSnapshot output — that
// is the only way rows ever reach firstBroken.
assert.strictEqual(Model.firstBroken(dirty.sources).id, "r1")

// a notification body inherits the label cap from the same normalization
const wasGreen = dirty.sources.map(r => Object.assign({}, r, { status: "success" }))
const notified = Model.transitionMessages(wasGreen, dirty.sources)
assert.ok(notified.length > 0)
assert.ok(notified.every(m => m.length <= Model.MAX_LABEL_CHARS + " could not be checked".length))

console.log("model_check: all assertions passed")

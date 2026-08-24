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
             fileUrlToPath }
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

console.log("model_check: all assertions passed")

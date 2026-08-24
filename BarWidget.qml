import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Ui
import "Model.js" as Model

BarWidget {
  id: root
  moduleName: "jellyfrog.everything-green"

  property var snapshot: Model.emptySnapshot()

  // The config file wins when it sets an interval (globally or on any single
  // source); otherwise the widget setting decides. The collector still skips
  // sources that are not due, so this is only the tick, not the fetch rate.
  readonly property int settingRefreshSec: Math.max(15, parseInt(setting("refreshIntervalSec", 60), 10) || 60)
  readonly property int refreshSec: {
    var fromConfig = root.snapshot ? Model.pollInterval(root.snapshot.pollIntervalSec) : 0
    return fromConfig > 0 ? fromConfig : root.settingRefreshSec
  }
  readonly property string barStyle: String(setting("barStyle", "Auto"))
  readonly property bool notifyOnFail: String(setting("notifyOnFail", "On")).toLowerCase() !== "off"
  readonly property string configPath: String(setting("configPath", ""))
  readonly property string collector: Model.fileUrlToPath(Qt.resolvedUrl("collect.py"))
  readonly property bool collecting: collectProc.running

  readonly property var sources: snapshot && Array.isArray(snapshot.sources) ? snapshot.sources : []
  readonly property bool alarming: Model.alarming(root.sources)
  readonly property string barLine: Model.barText(root.sources, root.barStyle)
  readonly property var barLines: Model.verticalLines(root.sources)

  readonly property var collectCommand: {
    var command = ["python3", root.collector]
    if (root.configPath !== "") command.push("--config", root.configPath)
    return command
  }

  function injectPanel() {
    var target = panelLoader.item
    if (!target) return
    if ("bar" in target) target.bar = root.bar
    if ("settings" in target) target.settings = root.settings
    if ("anchorItem" in target) target.anchorItem = button
    if ("hostWidget" in target) target.hostWidget = root
    if ("snapshot" in target) target.snapshot = root.snapshot
  }

  function applySnapshot(raw) {
    var next = Model.parseSnapshot(raw)
    if (!next) return
    if (root.notifyOnFail) {
      var messages = Model.transitionMessages(root.sources, next.sources)
      for (var i = 0; i < messages.length && i < 3; i++)
        Quickshell.execDetached(["omarchy-notification-send", "Everything Green", messages[i]])
    }
    root.snapshot = next
    if (panelLoader.item && "snapshot" in panelLoader.item)
      panelLoader.item.snapshot = next
  }

  function refresh() {
    if (!collectProc.running) collectProc.running = true
  }

  function openFirstBroken() {
    var row = Model.firstBroken(root.sources)
    var url = row ? Model.safeUrl(row.url) : ""
    if (url !== "") Quickshell.execDetached(["omarchy-launch-browser", url])
    else root.togglePanel()
  }

  function handlePress(buttonId) {
    if (buttonId === Qt.MiddleButton) {
      root.refresh()
      return
    }
    if (buttonId === Qt.RightButton) {
      root.openFirstBroken()
      return
    }
    root.togglePanel()
  }

  readonly property bool opened: panelLoader.item ? panelLoader.item.opened === true : false

  function open() {
    if (panelLoader.item && panelLoader.item.open) panelLoader.item.open()
  }

  function close() {
    if (panelLoader.item && panelLoader.item.close) panelLoader.item.close()
  }

  function togglePanel() {
    if (panelLoader.item && panelLoader.item.toggle) panelLoader.item.toggle()
  }

  readonly property bool popoutSwitchClosing: panelLoader.item ? panelLoader.item.popoutSwitchClosing === true : false

  function closeForPopoutSwitch() {
    if (panelLoader.item) panelLoader.item.closeForPopoutSwitch()
  }

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  onBarChanged: injectPanel()
  onSettingsChanged: injectPanel()
  onSnapshotChanged: injectPanel()

  Process {
    id: collectProc
    command: root.collectCommand
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: root.applySnapshot(text)
    }
    stderr: StdioCollector {
      id: collectStderr
      waitForEnd: true
    }
    onExited: function(exitCode) {
      if (exitCode !== 0)
        console.warn("everything-green collector failed", exitCode, String(collectStderr.text || "").trim())
    }
  }

  Timer {
    interval: root.refreshSec * 1000
    running: true
    repeat: true
    triggeredOnStart: true
    onTriggered: root.refresh()
  }

  Loader {
    id: panelLoader
    active: true
    source: Qt.resolvedUrl("Panel.qml")
    visible: false
    onLoaded: {
      root.injectPanel()
      Qt.callLater(root.injectPanel)
    }
  }

  IpcHandler {
    target: "jellyfrog.everything-green"

    function refresh(): void { root.broadcast("refresh") }
    function open(): void { root.open() }
    function close(): void { root.close() }
    function show(): void { root.open() }
    function hide(): void { root.close() }
    function toggle(): void { root.togglePanel() }
  }

  WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: root.vertical ? "" : root.barLine
    labelVisible: !root.vertical
    hasVisualContent: true
    tooltipText: Model.verdictTitle(root.sources, root.snapshot ? root.snapshot.configHint : "")
    useActiveColor: true
    active: root.alarming
    fixedHeight: root.vertical ? Math.max(Style.bar.iconSlot, verticalCol.implicitHeight) : -1

    onPressed: function(b) { root.handlePress(b) }

    Column {
      id: verticalCol
      visible: root.vertical
      anchors.centerIn: parent
      spacing: 0

      Repeater {
        model: root.vertical ? root.barLines : []

        OpticalGlyph {
          required property string modelData
          width: button.width
          height: Style.bar.iconSlot
          text: modelData
          fontFamily: button.fontFamily
          fontSize: button.fontSize
          color: button.active && button.useActiveColor ? button.activeColor : button.foreground
        }
      }
    }
  }
}

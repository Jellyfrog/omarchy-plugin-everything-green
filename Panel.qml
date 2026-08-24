import QtQuick
import Quickshell
import qs.Commons
import qs.Ui
import "Model.js" as Model

Panel {
  id: root
  moduleName: "jellyfrog.everything-green"
  ipcTarget: ""
  manageIpc: false

  property var snapshot: Model.emptySnapshot()
  property var anchorItem: null
  property var hostWidget: null
  property double nowMs: Date.now()
  readonly property var barIdentity: hostWidget || root

  readonly property color foreground: bar ? bar.foreground : Color.popups.text
  readonly property color accent: Color.accent
  readonly property color urgent: bar ? bar.urgent : Color.urgent
  readonly property color dim: Color.muted
  readonly property color hoverFill: Style.hoverFillFor(foreground, Color.accent)
  readonly property string fontFamily: bar ? bar.fontFamily : Style.font.family

  readonly property var sources: snapshot && Array.isArray(snapshot.sources) ? snapshot.sources : []
  readonly property string configHint: snapshot && snapshot.configHint ? String(snapshot.configHint) : ""
  readonly property string overall: Model.verdict(root.sources)
  readonly property string title: Model.verdictTitle(root.sources, root.configHint)
  readonly property bool collecting: hostWidget ? hostWidget.collecting === true : false
  readonly property string checkedLabel: {
    var age = snapshot ? Model.relativeTime(snapshot.generatedAt, root.nowMs) : ""
    return age === "" ? "No check yet" : "Checked " + age
  }
  readonly property string configFile: {
    if (snapshot && snapshot.configPath) return String(snapshot.configPath)
    var home = Quickshell.env("HOME") || "~"
    return home + "/.config/everything-green/config.toml"
  }

  function statusColor(status) {
    if (status === "failed" || status === "error") return root.urgent
    if (status === "warning") return root.accent
    if (status === "pending" || status === "canceled" || status === "unknown") return root.dim
    return root.foreground
  }

  function switchPanel(direction) {
    if (root.bar && typeof root.bar.switchPanelFrom === "function")
      return root.bar.switchPanelFrom(root.barIdentity, direction)
    return false
  }

  function refresh() {
    if (root.hostWidget && root.hostWidget.refresh) root.hostWidget.refresh()
  }

  // Model.safeUrl is the gate, not a formality: omarchy-launch-browser hands
  // its argument to the browser as argv, so a row URL that is not http(s)
  // would be opened as written — or, with a leading "-", read as a flag.
  function openRow(row) {
    var url = row ? Model.safeUrl(row.url) : ""
    if (url !== "") Quickshell.execDetached(["omarchy-launch-browser", url])
  }

  function openFirstBroken() {
    var row = Model.firstBroken(root.sources)
    if (row) openRow(row)
  }

  function shellQuote(text) {
    return "'" + String(text).replace(/'/g, "'\\''") + "'"
  }

  // Open the sources config in the default editor, seeding it from the
  // bundled example on first use so nobody starts from a blank file.
  function editConfig() {
    var target = root.configFile
    var example = Model.fileUrlToPath(Qt.resolvedUrl("config.example.toml"))
    var directory = target.substring(0, target.lastIndexOf("/"))
    var script = "mkdir -p " + shellQuote(directory)
      + " && { [ -e " + shellQuote(target) + " ] || cp " + shellQuote(example) + " " + shellQuote(target) + "; }"
      + "; exec omarchy-launch-editor " + shellQuote(target)
    Quickshell.execDetached(["bash", "-lc", script])
    root.close()
  }

  onOpenedChanged: {
    if (root.opened) {
      root.nowMs = Date.now()
      root.refresh()
    }
  }

  Timer {
    interval: 30000
    running: root.opened
    repeat: true
    onTriggered: root.nowMs = Date.now()
  }

  KeyboardPanel {
    id: panel
    anchorItem: root.anchorItem ? root.anchorItem : root
    owner: root.barIdentity
    bar: root.bar
    open: root.opened
    focusTarget: keyCatcher
    contentWidth: panel.fittedContentWidth(Style.space(420))
    contentHeight: panel.fittedContentHeight(content.implicitHeight)

    PanelKeyCatcher {
      id: keyCatcher
      anchors.fill: parent
      onCloseRequested: root.close()
      onTabRequested: function(direction) { root.switchPanel(direction) }
      onActivateRequested: root.openFirstBroken()
      onTextKey: function(t) {
        if (t === "r" || t === "R") root.refresh()
        else if (t === "e" || t === "E") root.editConfig()
        else if (t === "o" || t === "O") root.openFirstBroken()
      }

      Flickable {
        id: scroll
        anchors.fill: parent
        contentWidth: width
        contentHeight: content.implicitHeight
        clip: true
        boundsBehavior: Flickable.StopAtBounds
        interactive: contentHeight > height

        Column {
          id: content
          width: scroll.width
          spacing: Style.space(12)

          Item {
            width: parent.width
            implicitHeight: Math.max(heroIcon.implicitHeight, heroLabels.implicitHeight)

            Text {
              id: heroIcon
              anchors.left: parent.left
              anchors.verticalCenter: parent.verticalCenter
              text: Model.glyph(root.overall)
              textFormat: Text.PlainText
              color: root.statusColor(root.overall)
              font.family: root.fontFamily
              font.pixelSize: Style.font.display

              Behavior on color { ColorAnimation { duration: 220 } }
            }

            Column {
              id: heroLabels
              anchors.left: heroIcon.right
              anchors.leftMargin: Style.space(14)
              anchors.right: heroWord.left
              anchors.rightMargin: Style.space(12)
              anchors.verticalCenter: parent.verticalCenter
              spacing: Style.space(2)

              Text {
                width: parent.width
                text: root.title
                textFormat: Text.PlainText
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.title
                font.bold: true
                elide: Text.ElideRight
              }

              Text {
                width: parent.width
                text: root.checkedLabel.toUpperCase()
                textFormat: Text.PlainText
                color: root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                font.bold: true
                font.letterSpacing: 1
                elide: Text.ElideRight
              }
            }

            Text {
              id: heroWord
              anchors.right: parent.right
              anchors.verticalCenter: parent.verticalCenter
              text: Model.statusWord(root.overall)
              textFormat: Text.PlainText
              color: root.statusColor(root.overall)
              font.family: root.fontFamily
              font.pixelSize: Style.font.title
              font.bold: true
            }
          }

          PanelSeparator {
            width: parent.width
          }

          Column {
            width: parent.width
            spacing: Style.space(2)

            Repeater {
              model: root.sources

              delegate: Rectangle {
                id: sourceRow

                required property var modelData

                readonly property string rowStatus: String(modelData.status || "unknown")
                readonly property bool clickable: Model.safeUrl(modelData.url) !== ""

                width: content.width
                implicitHeight: rowLabels.implicitHeight + Style.space(12)
                radius: Style.space(6)
                color: rowMouse.containsMouse && clickable ? root.hoverFill : "transparent"

                MouseArea {
                  id: rowMouse
                  anchors.fill: parent
                  hoverEnabled: true
                  cursorShape: sourceRow.clickable ? Qt.PointingHandCursor : Qt.ArrowCursor
                  onClicked: root.openRow(sourceRow.modelData)
                }

                Text {
                  id: rowGlyph
                  anchors.left: parent.left
                  anchors.leftMargin: Style.space(8)
                  anchors.verticalCenter: parent.verticalCenter
                  width: Style.space(22)
                  horizontalAlignment: Text.AlignHCenter
                  text: Model.glyph(sourceRow.rowStatus)
                  textFormat: Text.PlainText
                  color: root.statusColor(sourceRow.rowStatus)
                  font.family: root.fontFamily
                  font.pixelSize: Style.font.body
                }

                Column {
                  id: rowLabels
                  anchors.left: rowGlyph.right
                  anchors.leftMargin: Style.space(8)
                  anchors.right: rowWord.left
                  anchors.rightMargin: Style.space(10)
                  anchors.verticalCenter: parent.verticalCenter
                  spacing: Style.space(1)

                  Text {
                    width: parent.width
                    text: String(sourceRow.modelData.label || sourceRow.modelData.id || "Pipeline")
                    textFormat: Text.PlainText
                    color: root.foreground
                    font.family: root.fontFamily
                    font.pixelSize: Style.font.body
                    font.bold: true
                    elide: Text.ElideRight
                  }

                  Text {
                    width: parent.width
                    visible: text !== ""
                    text: sourceRow.rowStatus === "error"
                      ? String(sourceRow.modelData.error || "could not fetch")
                      : Model.rowMeta(sourceRow.modelData, root.nowMs)
                    textFormat: Text.PlainText
                    color: sourceRow.rowStatus === "error" ? root.urgent : root.dim
                    font.family: root.fontFamily
                    font.pixelSize: Style.font.caption
                    elide: Text.ElideRight
                  }
                }

                Text {
                  id: rowWord
                  anchors.right: parent.right
                  anchors.rightMargin: Style.space(8)
                  anchors.verticalCenter: parent.verticalCenter
                  text: Model.statusWord(sourceRow.rowStatus)
                  textFormat: Text.PlainText
                  color: root.statusColor(sourceRow.rowStatus)
                  font.family: root.fontFamily
                  font.pixelSize: Style.font.caption
                  font.bold: true
                  font.letterSpacing: 0.8
                }
              }
            }

            Text {
              visible: root.sources.length === 0
              width: parent.width
              text: root.configHint !== "" ? root.configHint : "Fetching pipeline statuses…"
              textFormat: Text.PlainText
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.body
              horizontalAlignment: Text.AlignHCenter
              wrapMode: Text.WordWrap
              maximumLineCount: 4
              elide: Text.ElideRight
              topPadding: Style.space(10)
              bottomPadding: Style.space(10)
            }
          }

          Text {
            visible: root.configHint !== "" && root.sources.length > 0
            width: parent.width
            text: root.configHint
            textFormat: Text.PlainText
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            wrapMode: Text.WordWrap
            maximumLineCount: 4
            elide: Text.ElideRight
          }

          Row {
            width: parent.width
            spacing: Style.space(8)

            Button {
              width: (parent.width - parent.spacing) / 2
              text: "Refresh · R"
              iconText: "↻"
              iconSpinning: root.collecting
              foreground: root.foreground
              fontFamily: root.fontFamily
              focusable: true
              bordered: true
              enabled: !root.collecting
              onClicked: root.refresh()
            }

            Button {
              width: (parent.width - parent.spacing) / 2
              text: "Edit config · E"
              iconText: ""
              foreground: root.foreground
              fontFamily: root.fontFamily
              focusable: true
              bordered: true
              onClicked: root.editConfig()
            }
          }
        }
      }
    }
  }
}

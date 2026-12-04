import QtQuick
import QtQuick.Controls.impl
import QtQuick.Layouts
import QtQuick.Templates as T
import CanExplorer

// Pill shaped; highlighted and checked buttons are filled with the accent colour, flat buttons are text only.
// In a layout a button keeps its natural width while there is room and shrinks (eliding its text) when the
// window gets narrow. A button that should stretch sets Layout.fillWidth and Layout.maximumWidth: Infinity.
T.Button {
    id: control
    readonly property bool filled: control.highlighted || control.checked
    readonly property bool hasIcon: control.icon.name.length > 0 || control.icon.source.toString().length > 0

    Layout.fillWidth: true
    Layout.minimumWidth: Math.min(implicitWidth, 56)
    Layout.maximumWidth: Layout.preferredWidth >= 0 ? Layout.preferredWidth : Math.ceil(implicitWidth)  // layouts round down

    implicitWidth: Math.max(implicitBackgroundWidth + leftInset + rightInset,
                            implicitContentWidth + leftPadding + rightPadding)
    implicitHeight: Math.max(implicitBackgroundHeight + topInset + bottomInset,
                             implicitContentHeight + topPadding + bottomPadding)

    padding: 6
    horizontalPadding: 16
    spacing: 6
    icon.width: 16
    icon.height: 16
    icon.color: contentColor

    readonly property color contentColor: !control.enabled ? Theme.alpha(Theme.text, 0.35)
        : control.filled ? Theme.onAccent : control.flat ? Theme.accent : Theme.text

    // Text-only buttons elide when squeezed; IconLabel cannot elide, so buttons with an icon clip instead
    contentItem: Item {
        implicitWidth: control.hasIcon ? iconLabel.implicitWidth : textLabel.implicitWidth
        implicitHeight: control.hasIcon ? iconLabel.implicitHeight : textLabel.implicitHeight

        IconLabel {
            id: iconLabel
            anchors.fill: parent
            visible: control.hasIcon
            clip: true
            spacing: control.spacing
            mirrored: control.mirrored
            display: control.display
            icon: control.icon
            text: control.text
            font: control.font
            color: control.contentColor
        }
        Text {
            id: textLabel
            anchors.fill: parent
            visible: !control.hasIcon
            text: control.text
            font: control.font
            color: control.contentColor
            elide: Text.ElideRight
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
        }
    }

    background: Rectangle {
        implicitWidth: 80
        implicitHeight: 34
        radius: height / 2
        visible: !control.flat || control.hovered || control.down || control.visualFocus
        color: control.filled
            ? (!control.enabled ? Theme.alpha(Theme.accent, 0.4)
               : control.down ? Qt.darker(Theme.accent, 1.12)
               : control.hovered ? Qt.lighter(Theme.accent, 1.12) : Theme.accent)
            : control.flat ? Theme.alpha(Theme.accent, control.down ? 0.2 : 0.12)
            : control.down ? Theme.alpha(Theme.text, 0.16)
            : control.hovered && control.enabled ? Theme.alpha(Theme.text, 0.09) : Theme.cardAlt
        border.width: control.visualFocus ? 2 : 1
        border.color: control.visualFocus ? Theme.accent
            : control.filled || control.flat ? "transparent" : Theme.border
    }
}

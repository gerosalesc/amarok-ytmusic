/****************************************************************************************
 * Copyright (c) 2026 amarok-ytmusic contributors                                       *
 *                                                                                      *
 * This program is free software; you can redistribute it and/or modify it under        *
 * the terms of the GNU General Public License as published by the Free Software        *
 * Foundation; either version 2 of the License, or (at your option) any later           *
 * version.                                                                             *
 *                                                                                      *
 * This program is distributed in the hope that it will be useful, but WITHOUT ANY      *
 * WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A      *
 * PARTICULAR PURPOSE. See the GNU General Public License for more details.             *
 *                                                                                      *
 * You should have received a copy of the GNU General Public License along with         *
 * this program.  If not, see <http://www.gnu.org/licenses/>.                           *
 ****************************************************************************************/

import QtQuick 2.15
import QtQuick.Controls 2.15
import org.kde.kirigami 2.14 as Kirigami

MouseArea {
    id: root

    property string targetText: ""
    readonly property bool linkEnabled: targetText.trim() !== ""
    signal activated()

    anchors.fill: parent
    hoverEnabled: true
    enabled: linkEnabled
    cursorShape: linkEnabled ? Qt.PointingHandCursor : Qt.ArrowCursor

    onClicked: {
        if (linkEnabled) {
            root.activated()
        }
    }

    function copyTargetText() {
        copyHelper.text = targetText
        copyHelper.selectAll()
        copyHelper.copy()
    }

    TextEdit {
        id: copyHelper
        visible: false
        width: 1
        height: 1
    }

    ToolButton {
        id: copyButton

        anchors {
            right: parent.right
            verticalCenter: parent.verticalCenter
        }
        width: Kirigami.Units.iconSizes.small
        height: width
        z: 2
        opacity: root.containsMouse && root.linkEnabled ? 0.9 : 0.0
        visible: opacity > 0
        icon.name: "edit-copy"
        flat: true
        focusPolicy: Qt.NoFocus
        onClicked: root.copyTargetText()
    }
}

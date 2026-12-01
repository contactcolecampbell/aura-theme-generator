/*
    SPDX-License-Identifier: GPL-2.0-or-later
*/
import QtQuick
import QtQuick.Controls as QQC2
import QtQuick.Layouts
import org.kde.kirigami as Kirigami

ColumnLayout {
    id: root

    property var configDialog
    property var wallpaperConfiguration: wallpaper.configuration
    property var parentLayout

    property string cfg_Image: ""
    property string cfg_ImageDefault: ""
    property int cfg_FadeDuration: 1800
    property int cfg_FadeDurationDefault: 1800
    property int cfg_FillMode: 2
    property int cfg_FillModeDefault: 2
    property color cfg_Color: "#141618"
    property color cfg_ColorDefault: "#141618"

    signal configurationChanged()

    Kirigami.FormLayout {
        Layout.fillWidth: true

        QQC2.Label {
            Kirigami.FormData.label: "Managed by:"
            text: "Aura Wallpaper & Theme Engine"
        }

        QQC2.SpinBox {
            id: fadeSpin
            Kirigami.FormData.label: "Crossfade (ms):"
            from: 200
            to: 8000
            stepSize: 200
            value: root.cfg_FadeDuration
            onValueModified: {
                root.cfg_FadeDuration = value;
                root.configurationChanged();
            }
        }

        QQC2.Label {
            Kirigami.FormData.label: "Current Image:"
            text: root.cfg_Image || "(none)"
            elide: Text.ElideMiddle
            Layout.maximumWidth: 340
        }
    }
}

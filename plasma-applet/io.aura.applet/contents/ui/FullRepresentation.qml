/*
    SPDX-License-Identifier: GPL-2.0-or-later
*/
import QtQuick
import QtQuick.Layouts
import org.kde.kirigami as Kirigami
import org.kde.plasma.components as PlasmaComponents3
import org.kde.plasma.core as PlasmaCore
import org.kde.plasma.extras as PlasmaExtras
import org.kde.plasma.plasmoid

PlasmaExtras.Representation {
    id: rep

    required property var plasmoidRoot

    readonly property bool inPanel: [
        PlasmaCore.Types.TopEdge,
        PlasmaCore.Types.RightEdge,
        PlasmaCore.Types.BottomEdge,
        PlasmaCore.Types.LeftEdge
    ].includes(Plasmoid.location)

    readonly property var currentWp: plasmoidRoot.auraState ? plasmoidRoot.auraState.current_wallpaper : null
    readonly property var activeThemeObj: plasmoidRoot.auraState ? plasmoidRoot.auraState.active_theme : null
    readonly property var activeSteers: (activeThemeObj && activeThemeObj.steering_notes) ? activeThemeObj.steering_notes : []
    readonly property int bodyPt: Math.max(12, Math.round(Kirigami.Theme.defaultFont.pointSize * 1.25))
    readonly property int titlePt: bodyPt + 2
    readonly property int metaPt: Math.max(11, bodyPt - 1)

    readonly property real desiredHeight: {
        const hdrH = rep.header ? rep.header.implicitHeight : 76;
        let bodyH = mainCol.implicitHeight;
        if (rep.plasmoidRoot.activeTab === "settings") {
            bodyH = settingsCol.implicitHeight;
        } else if (rep.plasmoidRoot.activeTab === "saved") {
            bodyH = savedCol.implicitHeight;
        } else if (rep.plasmoidRoot.activeTab === "chat") {
            bodyH = chatCol.implicitHeight;
        }
        return Math.ceil(hdrH + bodyH + Kirigami.Units.largeSpacing * 2);
    }

    property int nowTickSec: Math.floor(Date.now() / 1000)

    Plasmoid.backgroundHints: inPanel ? PlasmaCore.Types.NoBackground : PlasmaCore.Types.DefaultBackground
    collapseMarginsHint: true
    Layout.minimumWidth: Kirigami.Units.gridUnit * 27
    Layout.preferredWidth: Kirigami.Units.gridUnit * 30
    Layout.minimumHeight: Math.min(Kirigami.Units.gridUnit * 59, desiredHeight)
    Layout.preferredHeight: Math.min(Kirigami.Units.gridUnit * 59, desiredHeight)

    Timer {
        interval: 15000
        repeat: true
        running: rep.visible
        onTriggered: rep.nowTickSec = Math.floor(Date.now() / 1000)
    }

    function spinBoxValue(spin) {
        if (spin && spin.contentItem && spin.contentItem.text !== undefined) {
            const parsed = parseInt(String(spin.contentItem.text).replace(/[^0-9-]/g, ""), 10);
            if (!isNaN(parsed)) {
                const clamped = Math.max(spin.from, Math.min(spin.to, parsed));
                if (spin.value !== clamped) {
                    spin.value = clamped;
                }
                return clamped;
            }
        }
        return spin ? spin.value : 0;
    }

    function countdownLabel() {
        const st = plasmoidRoot.auraState;
        if (!st) {
            return "Connecting…";
        }
        if (st.paused) {
            return "Paused";
        }
        const target = Number(st.next_rotation_at || 0);
        const mins = Math.max(0, Math.floor((target - nowTickSec) / 60));
        return mins > 0 ? ("Next in " + mins + "m") : "Rotating…";
    }

    function solarSubtitle() {
        const st = plasmoidRoot.auraState;
        if (!st || !st.solar) {
            return "Waiting for aurad…";
        }
        const phase = String(st.solar.phase || "day");
        const capPhase = phase.charAt(0).toUpperCase() + phase.slice(1);
        const mode = st.solar.is_dark ? "Dark" : "Light";
        const nextLbl = st.solar.next_transition_label ? (" · " + st.solar.next_transition_label) : "";
        return capPhase + " · " + mode + nextLbl + " · " + countdownLabel();
    }

    function syncControlsFromState() {
        const st = plasmoidRoot.auraState;
        if (!st) {
            return;
        }
        const tintIdx = ["off", "subtle", "balanced"].indexOf(String(st.tint_strength || "subtle").toLowerCase());
        if (tintIdx >= 0 && tintCombo.currentIndex !== tintIdx) {
            tintCombo.currentIndex = tintIdx;
        }
        const solarMode = (st.solar && st.solar.mode) ? String(st.solar.mode).toLowerCase() : "auto";
        const solarIdx = ["auto", "light", "dark"].indexOf(solarMode);
        if (solarIdx >= 0 && solarCombo.currentIndex !== solarIdx) {
            solarCombo.currentIndex = solarIdx;
        }
    }

    Connections {
        target: rep.plasmoidRoot
        function onAuraStateChanged() {
            rep.syncControlsFromState();
        }
        function onAuraConfigChanged() {
            const cfg = rep.plasmoidRoot.auraConfig || {};
            if (cfg.interval_minutes !== undefined) {
                intervalSpin.value = Number(cfg.interval_minutes);
            }
            if (cfg.fade_duration_ms !== undefined) {
                fadeSpin.value = Number(cfg.fade_duration_ms);
            }
            smoothThemeCheck.checked = cfg.smooth_theme_transition !== false;
            if (cfg.local_wallpaper_dirs !== undefined) {
                localDirsField.text = (cfg.local_wallpaper_dirs || []).join(", ");
            }
            ollamaCheck.checked = cfg.ollama_enabled !== false;
            const llmModels = ["gemini", "anthropic", "openai", "ollama", "auto"];
            const llmIdx = llmModels.indexOf(String(cfg.llm_provider || "gemini").toLowerCase());
            if (llmIdx >= 0 && llmProviderCombo.currentIndex !== llmIdx) {
                llmProviderCombo.currentIndex = llmIdx;
            }
            visionCheck.checked = cfg.vision_vetting_enabled !== false;
            aiWallpapersCheck.checked = !!cfg.ai_wallpapers_enabled;
            gtk4Check.checked = cfg.sync_gtk4_accent !== false;
            alacrittyCheck.checked = !!cfg.sync_alacritty;
            konsoleCheck.checked = !!cfg.sync_konsole;
        }
    }

    header: PlasmaExtras.PlasmoidHeading {
        contentItem: ColumnLayout {
            spacing: 6

            RowLayout {
                Layout.fillWidth: true
                spacing: Kirigami.Units.smallSpacing

                PlasmaComponents3.Label {
                    text: "Aura"
                    font.pointSize: rep.titlePt
                    font.weight: Font.DemiBold
                }

                PlasmaComponents3.Label {
                    Layout.fillWidth: true
                    horizontalAlignment: Text.AlignRight
                    text: rep.solarSubtitle()
                    font.pointSize: rep.metaPt
                    opacity: 0.78
                    elide: Text.ElideRight
                }
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: 4

                PlasmaComponents3.ToolButton {
                    Layout.fillWidth: true
                    icon.name: "dialog-messages"
                    text: "Chat"
                    font.pointSize: rep.metaPt
                    checkable: true
                    checked: rep.plasmoidRoot.activeTab === "chat"
                    onClicked: rep.plasmoidRoot.activeTab = "chat"
                }

                PlasmaComponents3.ToolButton {
                    Layout.fillWidth: true
                    icon.name: "rating"
                    text: {
                        const n = rep.plasmoidRoot.auraState
                                  ? Number(rep.plasmoidRoot.auraState.favorites_count || 0)
                                  : (rep.plasmoidRoot.savedWallpapers || []).length;
                        return n > 0 ? ("Saved (" + n + ")") : "Saved";
                    }
                    font.pointSize: rep.metaPt
                    checkable: true
                    checked: rep.plasmoidRoot.activeTab === "saved"
                    onClicked: rep.plasmoidRoot.activeTab = "saved"
                }

                PlasmaComponents3.ToolButton {
                    Layout.fillWidth: true
                    icon.name: "view-preview"
                    text: "Controls"
                    font.pointSize: rep.metaPt
                    checkable: true
                    checked: rep.plasmoidRoot.activeTab === "controls"
                    onClicked: rep.plasmoidRoot.activeTab = "controls"
                }

                PlasmaComponents3.ToolButton {
                    Layout.fillWidth: true
                    icon.name: "configure"
                    text: "Settings"
                    font.pointSize: rep.metaPt
                    checkable: true
                    checked: rep.plasmoidRoot.activeTab === "settings"
                    onClicked: rep.plasmoidRoot.activeTab = "settings"
                }
            }
        }
    }

    Item {
        anchors.fill: parent

        // ---- Main Controls View (full height, no scroll) ----
        ColumnLayout {
            id: mainCol
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: parent.top
            anchors.margins: Kirigami.Units.mediumSpacing
            visible: rep.plasmoidRoot.activeTab === "controls"
            spacing: Kirigami.Units.largeSpacing

            // Wallpaper Preview Card
            Rectangle {
                id: previewFrame
                Layout.fillWidth: true
                Layout.preferredHeight: 230
                radius: Kirigami.Units.cornerRadius
                color: Qt.rgba(0.5, 0.5, 0.5, 0.12)
                border.width: 1
                border.color: Qt.rgba(0.5, 0.5, 0.5, 0.25)
                clip: true

                readonly property string imgPath: (rep.currentWp && rep.currentWp.path) ? ("file://" + rep.currentWp.path) : ""

                Image {
                    anchors.fill: parent
                    anchors.margins: 1
                    source: previewFrame.imgPath
                    fillMode: Image.PreserveAspectCrop
                    asynchronous: true
                    cache: false
                    smooth: true
                }

                PlasmaComponents3.Label {
                    anchors.centerIn: parent
                    visible: previewFrame.imgPath === ""
                    text: "Waiting for wallpaper…"
                    font.pointSize: rep.bodyPt
                    opacity: 0.7
                }

                Rectangle {
                    anchors.fill: parent
                    color: Qt.rgba(0, 0, 0, 0.35)
                    visible: rep.plasmoidRoot.busy

                    PlasmaComponents3.BusyIndicator {
                        anchors.centerIn: parent
                        running: rep.plasmoidRoot.busy
                    }
                }
            }

            // Title + Attribution + Palette Swatches
            RowLayout {
                Layout.fillWidth: true
                spacing: Kirigami.Units.mediumSpacing

                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: 2

                    PlasmaComponents3.Label {
                        Layout.fillWidth: true
                        text: (rep.currentWp && rep.currentWp.title) ? rep.currentWp.title : "No active wallpaper"
                        font.pointSize: rep.titlePt
                        font.weight: Font.DemiBold
                        elide: Text.ElideRight
                    }

                    PlasmaComponents3.Label {
                        Layout.fillWidth: true
                        textFormat: Text.RichText
                        font.pointSize: rep.metaPt
                        opacity: 0.85
                        elide: Text.ElideRight
                        onLinkActivated: function(link) {
                            Qt.openUrlExternally(link);
                        }
                        text: {
                            const w = rep.currentWp;
                            if (!w) {
                                return "";
                            }
                            const author = w.author || w.source || "";
                            const lic = w.license ? (" (" + w.license + ")") : "";
                            if (w.source_url) {
                                return "<a href='" + w.source_url + "'>" + author + " · " + w.source + "</a>" + lic;
                            }
                            return author + " · " + w.source + lic;
                        }
                    }
                }

                Row {
                    spacing: 6
                    Repeater {
                        model: (rep.currentWp && rep.currentWp.palette && rep.currentWp.palette.swatches_hex) ? rep.currentWp.palette.swatches_hex.slice(0, 5) : []
                        delegate: Rectangle {
                            required property string modelData
                            width: 16
                            height: 16
                            radius: 8
                            color: modelData
                            border.width: 1
                            border.color: Qt.rgba(0.5, 0.5, 0.5, 0.45)
                        }
                    }
                }
            }

            // Feedback Row (Thumbs Up / Thumbs Down + Optional Reason)
            RowLayout {
                Layout.fillWidth: true
                spacing: Kirigami.Units.smallSpacing

                PlasmaComponents3.Button {
                    Layout.preferredHeight: 40
                    font.pointSize: rep.bodyPt
                    text: {
                        const w = rep.currentWp;
                        const up = w ? Number(w.upvotes || 0) : 0;
                        return up > 0 ? ("👍 " + up) : "👍 Like";
                    }
                    onClicked: {
                        rep.plasmoidRoot.postApi("/api/vote", {vote: 1, reason: reasonField.text.trim()}, false);
                        reasonField.text = "";
                    }
                }

                PlasmaComponents3.Button {
                    Layout.preferredHeight: 40
                    font.pointSize: rep.bodyPt
                    text: "👎"
                    PlasmaComponents3.ToolTip.text: "Never show again & skip"
                    PlasmaComponents3.ToolTip.visible: hovered
                    onClicked: {
                        rep.plasmoidRoot.postApi("/api/vote", {vote: -1, reason: reasonField.text.trim()}, true);
                        reasonField.text = "";
                    }
                }

                PlasmaComponents3.TextField {
                    id: reasonField
                    Layout.fillWidth: true
                    Layout.preferredHeight: 40
                    font.pointSize: rep.bodyPt
                    placeholderText: "Why? (optional learning note)"
                    onAccepted: {
                        rep.plasmoidRoot.postApi("/api/vote", {vote: 1, reason: text.trim()}, false);
                        text = "";
                    }
                }
            }

            // Steer Active Theme Input (keeps current theme)
            RowLayout {
                Layout.fillWidth: true
                visible: !rep.activeThemeObj || rep.activeThemeObj.kind !== "favorites"
                spacing: Kirigami.Units.smallSpacing

                PlasmaComponents3.TextField {
                    id: steerField
                    Layout.fillWidth: true
                    Layout.preferredHeight: 40
                    font.pointSize: rep.bodyPt
                    placeholderText: "Steer '" + (rep.activeThemeObj ? rep.activeThemeObj.name : "theme") + "': e.g. more snow peaks, no people..."
                    onAccepted: {
                        if (text.trim().length > 0) {
                            rep.plasmoidRoot.postApi("/api/steer", {instruction: text.trim()}, true);
                            text = "";
                        }
                    }
                }

                PlasmaComponents3.Button {
                    Layout.preferredHeight: 40
                    font.pointSize: rep.bodyPt
                    text: "Steer"
                    onClicked: {
                        if (steerField.text.trim().length > 0) {
                            rep.plasmoidRoot.postApi("/api/steer", {instruction: steerField.text.trim()}, true);
                            steerField.text = "";
                        }
                    }
                }
            }

            // Active Steer Chips
            Flow {
                Layout.fillWidth: true
                visible: rep.activeSteers.length > 0
                spacing: Kirigami.Units.smallSpacing

                Repeater {
                    model: rep.activeSteers
                    delegate: Rectangle {
                        required property string modelData
                        height: 30
                        width: chipRow.implicitWidth + 12
                        radius: 6
                        color: Qt.rgba(Kirigami.Theme.highlightColor.r, Kirigami.Theme.highlightColor.g, Kirigami.Theme.highlightColor.b, 0.16)
                        border.width: 1
                        border.color: Qt.rgba(Kirigami.Theme.highlightColor.r, Kirigami.Theme.highlightColor.g, Kirigami.Theme.highlightColor.b, 0.45)

                        Row {
                            id: chipRow
                            anchors.centerIn: parent
                            spacing: 4

                            PlasmaComponents3.Label {
                                anchors.verticalCenter: parent.verticalCenter
                                text: "↳ " + modelData
                                font.pointSize: rep.metaPt
                            }

                            PlasmaComponents3.ToolButton {
                                anchors.verticalCenter: parent.verticalCenter
                                width: 22
                                height: 22
                                icon.name: "edit-delete-remove"
                                PlasmaComponents3.ToolTip.text: "Remove steering note"
                                PlasmaComponents3.ToolTip.visible: hovered
                                onClicked: rep.plasmoidRoot.postApi("/api/clear_steer", {note: modelData}, false)
                            }
                        }
                    }
                }
            }

            // Theme Prompt Input
            RowLayout {
                Layout.fillWidth: true
                spacing: Kirigami.Units.smallSpacing

                PlasmaComponents3.TextField {
                    id: themePromptField
                    Layout.fillWidth: true
                    Layout.preferredHeight: 40
                    font.pointSize: rep.bodyPt
                    placeholderText: "New theme: skiing, cyberpunk, dogs..."
                    onAccepted: {
                        if (text.trim().length > 0) {
                            rep.plasmoidRoot.postApi("/api/theme", {prompt: text.trim()}, true);
                            text = "";
                        }
                    }
                }

                PlasmaComponents3.Button {
                    Layout.preferredHeight: 40
                    font.pointSize: rep.bodyPt
                    text: "Apply"
                    onClicked: {
                        if (themePromptField.text.trim().length > 0) {
                            rep.plasmoidRoot.postApi("/api/theme", {prompt: themePromptField.text.trim()}, true);
                            themePromptField.text = "";
                        }
                    }
                }
            }

            // Theme Pills (★ Favorites, ✦ Discover, Custom Themes)
            Flow {
                Layout.fillWidth: true
                spacing: Kirigami.Units.smallSpacing

                Repeater {
                    model: rep.plasmoidRoot.auraState ? (rep.plasmoidRoot.auraState.themes || []) : []
                    delegate: Row {
                        required property var modelData
                        spacing: 2

                        PlasmaComponents3.Button {
                            height: 36
                            font.pointSize: rep.bodyPt
                            checkable: true
                            checked: !!modelData.is_active
                            highlighted: !!modelData.is_active
                            text: {
                                if (modelData.kind === "favorites") {
                                    return "★ " + modelData.name;
                                }
                                if (modelData.kind === "discover") {
                                    return "✦ " + modelData.name;
                                }
                                return modelData.name;
                            }
                            onClicked: rep.plasmoidRoot.postApi("/api/theme", {prompt: modelData.slug}, true)
                        }

                        PlasmaComponents3.ToolButton {
                            visible: modelData.kind === "custom"
                            width: 28
                            height: 36
                            icon.name: "edit-delete-remove"
                            PlasmaComponents3.ToolTip.text: "Delete '" + modelData.name + "'"
                            PlasmaComponents3.ToolTip.visible: hovered
                            onClicked: rep.plasmoidRoot.postApi("/api/delete_theme", {slug: modelData.slug}, false)
                        }
                    }
                }
            }

            // Notice / Error banner
            PlasmaComponents3.Label {
                Layout.fillWidth: true
                visible: rep.plasmoidRoot.statusNotice !== ""
                text: rep.plasmoidRoot.statusNotice
                font.pointSize: rep.metaPt
                color: Kirigami.Theme.neutralTextColor
                wrapMode: Text.WordWrap
            }

            // Bottom Action Bar
            RowLayout {
                Layout.fillWidth: true
                spacing: Kirigami.Units.smallSpacing

                PlasmaComponents3.Button {
                    Layout.preferredHeight: 38
                    font.pointSize: rep.bodyPt
                    icon.name: "go-next"
                    text: "Next"
                    onClicked: rep.plasmoidRoot.postApi("/api/next", {}, true)
                }

                PlasmaComponents3.Button {
                    Layout.preferredHeight: 38
                    font.pointSize: rep.bodyPt
                    icon.name: (rep.plasmoidRoot.auraState && rep.plasmoidRoot.auraState.paused) ? "media-playback-start" : "media-playback-pause"
                    text: (rep.plasmoidRoot.auraState && rep.plasmoidRoot.auraState.paused) ? "Resume" : "Pause"
                    onClicked: {
                        const paused = !!(rep.plasmoidRoot.auraState && rep.plasmoidRoot.auraState.paused);
                        rep.plasmoidRoot.postApi("/api/pause", {minutes: paused ? 0 : 60}, false);
                    }
                }

                PlasmaComponents3.ComboBox {
                    id: tintCombo
                    Layout.preferredHeight: 38
                    Layout.preferredWidth: 105
                    font.pointSize: rep.bodyPt
                    model: ["Off", "Subtle", "Balanced"]
                    onActivated: function(idx) {
                        const val = ["off", "subtle", "balanced"][idx];
                        const cur = rep.plasmoidRoot.auraState ? String(rep.plasmoidRoot.auraState.tint_strength || "subtle") : "subtle";
                        if (val && val !== cur) {
                            rep.plasmoidRoot.postApi("/api/tint", {strength: val}, false);
                        }
                    }
                }

                PlasmaComponents3.ComboBox {
                    id: solarCombo
                    Layout.preferredHeight: 38
                    Layout.preferredWidth: 105
                    font.pointSize: rep.bodyPt
                    model: ["Auto", "Light", "Dark"]
                    onActivated: function(idx) {
                        const val = ["auto", "light", "dark"][idx];
                        const st = rep.plasmoidRoot.auraState;
                        const cur = (st && st.solar && st.solar.mode) ? String(st.solar.mode) : "auto";
                        if (val && val !== cur) {
                            rep.plasmoidRoot.postApi("/api/solar", {mode: val}, false);
                        }
                    }
                }
            }
        }

        // ---- Saved Wallpapers Gallery View ----
        ColumnLayout {
            id: savedCol
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: parent.top
            anchors.margins: Kirigami.Units.mediumSpacing
            visible: rep.plasmoidRoot.activeTab === "saved"
            spacing: Kirigami.Units.smallSpacing

            property string themeFilter: "All themes"

            readonly property var availableThemeNames: {
                const list = rep.plasmoidRoot.savedWallpapers || [];
                const seen = {};
                const names = [];
                for (let i = 0; i < list.length; i++) {
                    const ths = list[i].themes || [];
                    for (let j = 0; j < ths.length; j++) {
                        const nm = String(ths[j].name || "").trim();
                        if (nm && !seen[nm]) {
                            seen[nm] = true;
                            names.push(nm);
                        }
                    }
                }
                names.sort();
                return ["All themes"].concat(names);
            }

            readonly property var filteredWallpapers: {
                const list = rep.plasmoidRoot.savedWallpapers || [];
                if (themeFilter === "All themes") {
                    return list;
                }
                const out = [];
                for (let i = 0; i < list.length; i++) {
                    const ths = list[i].themes || [];
                    for (let j = 0; j < ths.length; j++) {
                        if (String(ths[j].name || "") === themeFilter) {
                            out.push(list[i]);
                            break;
                        }
                    }
                }
                return out;
            }

            onAvailableThemeNamesChanged: {
                const idx = availableThemeNames.indexOf(themeFilter);
                if (idx < 0) {
                    themeFilter = "All themes";
                    savedThemeFilter.currentIndex = 0;
                } else if (savedThemeFilter.currentIndex !== idx) {
                    savedThemeFilter.currentIndex = idx;
                }
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: Kirigami.Units.smallSpacing

                PlasmaComponents3.ComboBox {
                    id: savedThemeFilter
                    Layout.fillWidth: true
                    font.pointSize: rep.metaPt
                    model: savedCol.availableThemeNames
                    onActivated: function(idx) {
                        savedCol.themeFilter = String(savedCol.availableThemeNames[idx] || "All themes");
                    }
                }

                PlasmaComponents3.Button {
                    Layout.preferredHeight: 34
                    font.pointSize: rep.metaPt
                    checkable: true
                    checked: !!(rep.activeThemeObj && rep.activeThemeObj.kind === "favorites")
                    highlighted: checked
                    text: "★ Cycle Saved"
                    PlasmaComponents3.ToolTip.visible: hovered
                    PlasmaComponents3.ToolTip.text: "Switch Aura to cycle only Saved wallpapers"
                    onClicked: rep.plasmoidRoot.postApi("/api/theme", {prompt: "favorites"}, true)
                }

                PlasmaComponents3.ToolButton {
                    icon.name: "view-refresh"
                    PlasmaComponents3.ToolTip.visible: hovered
                    PlasmaComponents3.ToolTip.text: "Refresh saved wallpapers"
                    onClicked: rep.plasmoidRoot.fetchFavorites()
                }
            }

            GridView {
                id: savedGrid
                Layout.fillWidth: true
                Layout.preferredHeight: 500
                clip: true
                cellWidth: Math.max(140, Math.floor((savedGrid.width - 12) / 2))
                cellHeight: 146
                model: savedCol.filteredWallpapers
                PlasmaComponents3.ScrollBar.vertical: PlasmaComponents3.ScrollBar {}

                PlasmaComponents3.Label {
                    anchors.centerIn: parent
                    width: parent.width - 32
                    visible: savedGrid.count === 0
                    horizontalAlignment: Text.AlignHCenter
                    wrapMode: Text.WordWrap
                    font.pointSize: rep.bodyPt
                    opacity: 0.72
                    text: "No saved wallpapers yet. Click 👍 Like on any wallpaper in Chat or Controls to save it here."
                }

                delegate: Item {
                    id: savedTile
                    required property var modelData
                    width: savedGrid.cellWidth
                    height: savedGrid.cellHeight

                    Rectangle {
                        id: savedCard
                        readonly property bool isActive: !!(rep.currentWp && Number(rep.currentWp.id) === Number(savedTile.modelData.id))
                        anchors.fill: parent
                        anchors.margins: 4
                        radius: Kirigami.Units.cornerRadius
                        clip: true
                        color: Qt.rgba(0.5, 0.5, 0.5, 0.14)
                        border.width: (isActive || savedCardMouse.containsMouse) ? 2 : 1
                        border.color: (isActive || savedCardMouse.containsMouse)
                                      ? Kirigami.Theme.highlightColor
                                      : Qt.rgba(0.5, 0.5, 0.5, 0.28)

                        Image {
                            anchors.fill: parent
                            anchors.margins: 1
                            source: savedTile.modelData.path
                                    ? ("file://" + savedTile.modelData.path)
                                    : (savedTile.modelData.thumb_url || "")
                            fillMode: Image.PreserveAspectCrop
                            asynchronous: true
                            cache: false
                            smooth: true
                        }

                        MouseArea {
                            id: savedCardMouse
                            anchors.fill: parent
                            hoverEnabled: true
                            cursorShape: Qt.PointingHandCursor
                            onClicked: rep.plasmoidRoot.applyWallpaperId(savedTile.modelData.id)
                        }

                        PlasmaComponents3.ToolTip.visible: savedCardMouse.containsMouse
                        PlasmaComponents3.ToolTip.text: {
                            const w = savedTile.modelData;
                            const dims = (w.width > 0 && w.height > 0) ? (" (" + w.width + "x" + w.height + ")") : "";
                            return "Click to apply: " + String(w.title || ("#" + w.id)) + dims;
                        }

                        // Top-left Active indicator
                        Rectangle {
                            anchors.top: parent.top
                            anchors.left: parent.left
                            anchors.margins: 6
                            visible: savedCard.isActive
                            z: 2
                            height: activeBadgeLbl.implicitHeight + 4
                            width: activeBadgeLbl.implicitWidth + 10
                            radius: 6
                            color: Kirigami.Theme.highlightColor

                            PlasmaComponents3.Label {
                                id: activeBadgeLbl
                                anchors.centerIn: parent
                                text: "Active"
                                font.pointSize: Math.max(8, rep.metaPt - 2)
                                font.weight: Font.DemiBold
                                color: "#ffffff"
                            }
                        }

                        // Top-right quick overlay actions (Source link & Remove from Saved)
                        Row {
                            anchors.top: parent.top
                            anchors.right: parent.right
                            anchors.margins: 6
                            spacing: 4
                            z: 2

                            Rectangle {
                                width: 24
                                height: 24
                                radius: 12
                                visible: !!savedTile.modelData.source_url
                                color: srcBtnMouse.containsMouse ? Qt.rgba(0, 0, 0, 0.86) : Qt.rgba(0, 0, 0, 0.58)

                                Kirigami.Icon {
                                    anchors.centerIn: parent
                                    width: 14
                                    height: 14
                                    source: "internet-web-browser"
                                    isMask: true
                                    color: "#ffffff"
                                }

                                MouseArea {
                                    id: srcBtnMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: Qt.openUrlExternally(savedTile.modelData.source_url)
                                }

                                PlasmaComponents3.ToolTip.visible: srcBtnMouse.containsMouse
                                PlasmaComponents3.ToolTip.text: "Open original source page"
                            }

                            Rectangle {
                                width: 24
                                height: 24
                                radius: 12
                                color: rmBtnMouse.containsMouse ? Qt.rgba(0.75, 0.15, 0.15, 0.90) : Qt.rgba(0, 0, 0, 0.58)

                                Kirigami.Icon {
                                    anchors.centerIn: parent
                                    width: 14
                                    height: 14
                                    source: "edit-delete-remove"
                                    isMask: true
                                    color: "#ffffff"
                                }

                                MouseArea {
                                    id: rmBtnMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: rep.plasmoidRoot.unfavoriteWallpaper(savedTile.modelData.id)
                                }

                                PlasmaComponents3.ToolTip.visible: rmBtnMouse.containsMouse
                                PlasmaComponents3.ToolTip.text: "Remove from Saved (does not ban)"
                            }
                        }

                        // Bottom scrim with title, palette dots, theme & resolution
                        Rectangle {
                            anchors.left: parent.left
                            anchors.right: parent.right
                            anchors.bottom: parent.bottom
                            height: savedCaptionCol.implicitHeight + 10
                            color: Qt.rgba(0, 0, 0, 0.72)

                            ColumnLayout {
                                id: savedCaptionCol
                                anchors.left: parent.left
                                anchors.right: parent.right
                                anchors.verticalCenter: parent.verticalCenter
                                anchors.leftMargin: 6
                                anchors.rightMargin: 6
                                spacing: 2

                                RowLayout {
                                    Layout.fillWidth: true
                                    spacing: 4

                                    PlasmaComponents3.Label {
                                        Layout.fillWidth: true
                                        text: String(savedTile.modelData.title || ("#" + savedTile.modelData.id))
                                        font.pointSize: Math.max(9, rep.metaPt - 1)
                                        font.weight: Font.DemiBold
                                        color: "#ffffff"
                                        elide: Text.ElideRight
                                    }

                                    Row {
                                        spacing: 3
                                        Repeater {
                                            model: (savedTile.modelData.palette && savedTile.modelData.palette.swatches_hex)
                                                   ? savedTile.modelData.palette.swatches_hex.slice(0, 4)
                                                   : []
                                            delegate: Rectangle {
                                                required property string modelData
                                                width: 8
                                                height: 8
                                                radius: 4
                                                color: modelData
                                                border.width: 1
                                                border.color: Qt.rgba(1, 1, 1, 0.4)
                                            }
                                        }
                                    }
                                }

                                PlasmaComponents3.Label {
                                    Layout.fillWidth: true
                                    font.pointSize: Math.max(8, rep.metaPt - 2)
                                    color: "#e0e0e0"
                                    elide: Text.ElideRight
                                    text: {
                                        const w = savedTile.modelData;
                                        const ths = w.themes || [];
                                        const lbl = ths.length > 0 ? String(ths[0].name) : String(w.source || "");
                                        const dims = (w.width > 0 && w.height > 0) ? (" · " + w.width + "x" + w.height) : "";
                                        const stars = Number(w.upvotes || 0) > 1 ? (" · ★" + w.upvotes) : "";
                                        return lbl + dims + stars;
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }

        // ---- Live AI Curator Chat View ----
        ColumnLayout {
            id: chatCol
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: parent.top
            anchors.margins: Kirigami.Units.mediumSpacing
            visible: rep.plasmoidRoot.activeTab === "chat"
            spacing: Kirigami.Units.smallSpacing

            RowLayout {
                Layout.fillWidth: true
                spacing: Kirigami.Units.smallSpacing

                Rectangle {
                    Layout.fillWidth: true
                    Layout.preferredHeight: 32
                    radius: Kirigami.Units.cornerRadius
                    color: Qt.rgba(0.5, 0.5, 0.5, 0.12)
                    border.width: 1
                    border.color: aiPillMouse.containsMouse ? Kirigami.Theme.highlightColor : Qt.rgba(0.5, 0.5, 0.5, 0.25)

                    PlasmaComponents3.Label {
                        anchors.fill: parent
                        anchors.leftMargin: 8
                        anchors.rightMargin: 8
                        verticalAlignment: Text.AlignVCenter
                        elide: Text.ElideRight
                        font.pointSize: rep.metaPt
                        text: {
                            const ls = rep.plasmoidRoot.llmStatus || ({});
                            const activeProv = ls.active_provider ? String(ls.active_provider) : "ollama";
                            const cfgProv = ls.configured_provider ? String(ls.configured_provider) : "gemini";
                            const modelName = ls.model ? String(ls.model) : "qwen3.5:9b";
                            if (cfgProv !== activeProv && cfgProv !== "auto") {
                                return "AI: " + activeProv + " (" + modelName + ") · add " + cfgProv + " key";
                            }
                            return "AI: " + activeProv + " (" + modelName + ")";
                        }
                    }

                    MouseArea {
                        id: aiPillMouse
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: rep.plasmoidRoot.activeTab = "settings"
                    }

                    PlasmaComponents3.ToolTip.visible: aiPillMouse.containsMouse
                    PlasmaComponents3.ToolTip.text: "Configure AI provider or add API key in Settings"
                }

                PlasmaComponents3.Button {
                    Layout.preferredHeight: 32
                    font.pointSize: rep.metaPt
                    text: "Broaden"
                    enabled: !rep.plasmoidRoot.chatBusy
                    onClicked: rep.plasmoidRoot.sendChat("Reset narrow filters and broaden variety for this theme")
                }

                PlasmaComponents3.Button {
                    Layout.preferredHeight: 32
                    font.pointSize: rep.metaPt
                    text: "Clear"
                    enabled: !rep.plasmoidRoot.chatBusy && (rep.plasmoidRoot.chatMessages || []).length > 0
                    onClicked: rep.plasmoidRoot.clearChat()
                }
            }

            ListView {
                id: chatList
                Layout.fillWidth: true
                Layout.preferredHeight: 370
                clip: true
                spacing: Kirigami.Units.mediumSpacing
                model: rep.plasmoidRoot.chatMessages || []
                PlasmaComponents3.ScrollBar.vertical: PlasmaComponents3.ScrollBar {}

                onCountChanged: Qt.callLater(function() {
                    chatList.positionViewAtEnd();
                })

                ColumnLayout {
                    anchors.centerIn: parent
                    width: parent.width - 24
                    visible: chatList.count === 0
                    spacing: Kirigami.Units.mediumSpacing

                    PlasmaComponents3.Label {
                        Layout.fillWidth: true
                        horizontalAlignment: Text.AlignHCenter
                        wrapMode: Text.WordWrap
                        font.pointSize: rep.bodyPt
                        opacity: 0.78
                        text: "Chat to steer mood, critique the current wallpaper, reset narrow filters, or browse 4 visual picks."
                    }

                    Flow {
                        Layout.fillWidth: true
                        spacing: 6

                        Repeater {
                            model: ["Reset filters & broaden", "Show 4 fresh picks", "Darker & moodier", "Less cluttered"]
                            delegate: PlasmaComponents3.Button {
                                required property string modelData
                                font.pointSize: rep.metaPt
                                text: modelData
                                enabled: !rep.plasmoidRoot.chatBusy
                                onClicked: rep.plasmoidRoot.sendChat(modelData)
                            }
                        }
                    }
                }

                delegate: ColumnLayout {
                    id: msgDelegate
                    required property var modelData
                    readonly property bool isUser: String(modelData.role || "") === "user"
                    width: chatList.width - 14
                    spacing: 6

                    Rectangle {
                        Layout.fillWidth: true
                        implicitHeight: bubbleCol.implicitHeight + 16
                        radius: Kirigami.Units.cornerRadius
                        color: msgDelegate.isUser
                               ? Qt.rgba(Kirigami.Theme.highlightColor.r, Kirigami.Theme.highlightColor.g, Kirigami.Theme.highlightColor.b, 0.18)
                               : Qt.rgba(0.5, 0.5, 0.5, 0.10)
                        border.width: 1
                        border.color: msgDelegate.isUser
                                      ? Qt.rgba(Kirigami.Theme.highlightColor.r, Kirigami.Theme.highlightColor.g, Kirigami.Theme.highlightColor.b, 0.42)
                                      : Qt.rgba(0.5, 0.5, 0.5, 0.25)

                        ColumnLayout {
                            id: bubbleCol
                            anchors.fill: parent
                            anchors.margins: 8
                            spacing: 3

                            PlasmaComponents3.Label {
                                Layout.fillWidth: true
                                font.pointSize: Math.max(9, rep.metaPt - 1)
                                font.weight: Font.DemiBold
                                opacity: 0.72
                                text: msgDelegate.isUser
                                      ? "You"
                                      : ("Aura" + (msgDelegate.modelData.provider ? (" · " + msgDelegate.modelData.provider) : ""))
                            }

                            PlasmaComponents3.Label {
                                Layout.fillWidth: true
                                font.pointSize: rep.bodyPt
                                wrapMode: Text.WordWrap
                                text: String(msgDelegate.modelData.text || "")
                            }
                        }
                    }

                    GridLayout {
                        Layout.fillWidth: true
                        visible: !!(msgDelegate.modelData.picks && msgDelegate.modelData.picks.length > 0)
                        columns: 2
                        columnSpacing: 6
                        rowSpacing: 6

                        Repeater {
                            model: msgDelegate.modelData.picks || []
                            delegate: Rectangle {
                                id: pickCard
                                required property var modelData
                                readonly property bool isActive: !!(rep.currentWp && Number(rep.currentWp.id) === Number(modelData.id))
                                Layout.fillWidth: true
                                Layout.preferredHeight: 96
                                radius: Kirigami.Units.cornerRadius
                                clip: true
                                color: Qt.rgba(0.5, 0.5, 0.5, 0.12)
                                border.width: (isActive || pickMouse.containsMouse) ? 2 : 1
                                border.color: (isActive || pickMouse.containsMouse)
                                              ? Kirigami.Theme.highlightColor
                                              : Qt.rgba(0.5, 0.5, 0.5, 0.30)

                                Image {
                                    anchors.fill: parent
                                    anchors.margins: 1
                                    source: pickCard.modelData.local_path
                                            ? ("file://" + pickCard.modelData.local_path)
                                            : (pickCard.modelData.thumb_url || "")
                                    fillMode: Image.PreserveAspectCrop
                                    asynchronous: true
                                    cache: false
                                    smooth: true
                                }

                                Rectangle {
                                    anchors.left: parent.left
                                    anchors.right: parent.right
                                    anchors.bottom: parent.bottom
                                    height: pickLbl.implicitHeight + 6
                                    color: Qt.rgba(0, 0, 0, 0.68)

                                    PlasmaComponents3.Label {
                                        id: pickLbl
                                        anchors.left: parent.left
                                        anchors.right: parent.right
                                        anchors.verticalCenter: parent.verticalCenter
                                        anchors.margins: 4
                                        text: String(pickCard.modelData.title || ("#" + pickCard.modelData.id))
                                              + (pickCard.modelData.source ? (" · " + pickCard.modelData.source) : "")
                                        font.pointSize: Math.max(9, rep.metaPt - 1)
                                        color: "#ffffff"
                                        elide: Text.ElideRight
                                    }
                                }

                                MouseArea {
                                    id: pickMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: rep.plasmoidRoot.applyWallpaperId(pickCard.modelData.id)
                                }

                                PlasmaComponents3.ToolTip.visible: pickMouse.containsMouse
                                PlasmaComponents3.ToolTip.text: "Click to apply wallpaper: " + String(pickCard.modelData.title || pickCard.modelData.id)
                            }
                        }
                    }
                }
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: Kirigami.Units.smallSpacing

                PlasmaComponents3.TextField {
                    id: chatInput
                    Layout.fillWidth: true
                    Layout.preferredHeight: 38
                    font.pointSize: rep.bodyPt
                    placeholderText: "Ask Aura to broaden, adjust mood, or show 4 picks…"
                    enabled: !rep.plasmoidRoot.chatBusy
                    Keys.onReturnPressed: sendBtn.clicked()
                    Keys.onEnterPressed: sendBtn.clicked()
                }

                PlasmaComponents3.BusyIndicator {
                    visible: rep.plasmoidRoot.chatBusy
                    running: rep.plasmoidRoot.chatBusy
                    Layout.preferredWidth: 28
                    Layout.preferredHeight: 28
                }

                PlasmaComponents3.Button {
                    id: sendBtn
                    Layout.preferredHeight: 38
                    font.pointSize: rep.bodyPt
                    icon.name: "document-send"
                    text: "Send"
                    enabled: !rep.plasmoidRoot.chatBusy && chatInput.text.trim().length > 0
                    onClicked: {
                        const t = chatInput.text.trim();
                        if (t.length > 0) {
                            chatInput.text = "";
                            rep.plasmoidRoot.sendChat(t);
                        }
                    }
                }
            }

            PlasmaComponents3.Label {
                Layout.fillWidth: true
                visible: rep.plasmoidRoot.statusNotice !== ""
                text: rep.plasmoidRoot.statusNotice
                font.pointSize: rep.metaPt
                color: Kirigami.Theme.neutralTextColor
                wrapMode: Text.WordWrap
            }

            // Compact Current Wallpaper / Theme & Quick Feedback Footer
            Rectangle {
                Layout.fillWidth: true
                implicitHeight: chatNowCol.implicitHeight + 14
                radius: Kirigami.Units.cornerRadius
                color: Qt.rgba(0.5, 0.5, 0.5, 0.08)
                border.width: 1
                border.color: Qt.rgba(0.5, 0.5, 0.5, 0.22)

                ColumnLayout {
                    id: chatNowCol
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.top: parent.top
                    anchors.margins: 7
                    spacing: Kirigami.Units.smallSpacing

                    RowLayout {
                        Layout.fillWidth: true
                        spacing: Kirigami.Units.smallSpacing

                        Rectangle {
                            id: chatThumbBox
                            Layout.preferredWidth: 84
                            Layout.preferredHeight: 52
                            radius: Math.max(4, Kirigami.Units.cornerRadius - 2)
                            color: Qt.rgba(0.5, 0.5, 0.5, 0.14)
                            border.width: 1
                            border.color: chatThumbMouse.containsMouse ? Kirigami.Theme.highlightColor : Qt.rgba(0.5, 0.5, 0.5, 0.28)
                            clip: true

                            readonly property string imgPath: (rep.currentWp && rep.currentWp.path) ? ("file://" + rep.currentWp.path) : ""

                            Image {
                                anchors.fill: parent
                                anchors.margins: 1
                                source: chatThumbBox.imgPath
                                fillMode: Image.PreserveAspectCrop
                                asynchronous: true
                                cache: false
                                smooth: true
                            }

                            Rectangle {
                                anchors.fill: parent
                                color: Qt.rgba(0, 0, 0, 0.35)
                                visible: rep.plasmoidRoot.busy

                                PlasmaComponents3.BusyIndicator {
                                    anchors.centerIn: parent
                                    width: 24
                                    height: 24
                                    running: rep.plasmoidRoot.busy
                                }
                            }

                            MouseArea {
                                id: chatThumbMouse
                                anchors.fill: parent
                                hoverEnabled: true
                                cursorShape: Qt.PointingHandCursor
                                onClicked: rep.plasmoidRoot.activeTab = "controls"
                            }

                            PlasmaComponents3.ToolTip.visible: chatThumbMouse.containsMouse
                            PlasmaComponents3.ToolTip.text: "Open full Controls view"
                        }

                        ColumnLayout {
                            Layout.fillWidth: true
                            spacing: 2

                            RowLayout {
                                Layout.fillWidth: true
                                spacing: 6

                                PlasmaComponents3.Label {
                                    Layout.fillWidth: true
                                    text: (rep.currentWp && rep.currentWp.title) ? rep.currentWp.title : "No active wallpaper"
                                    font.pointSize: rep.metaPt
                                    font.weight: Font.DemiBold
                                    elide: Text.ElideRight
                                }

                                Row {
                                    spacing: 4
                                    Repeater {
                                        model: (rep.currentWp && rep.currentWp.palette && rep.currentWp.palette.swatches_hex) ? rep.currentWp.palette.swatches_hex.slice(0, 4) : []
                                        delegate: Rectangle {
                                            required property string modelData
                                            width: 10
                                            height: 10
                                            radius: 5
                                            color: modelData
                                            border.width: 1
                                            border.color: Qt.rgba(0.5, 0.5, 0.5, 0.45)
                                        }
                                    }
                                }
                            }

                            PlasmaComponents3.Label {
                                Layout.fillWidth: true
                                font.pointSize: Math.max(9, rep.metaPt - 1)
                                opacity: 0.80
                                elide: Text.ElideRight
                                text: "Theme: "
                                      + (rep.activeThemeObj ? rep.activeThemeObj.name : "Aura")
                                      + (rep.currentWp && rep.currentWp.source ? (" · " + rep.currentWp.source) : "")
                            }
                        }

                        PlasmaComponents3.ToolButton {
                            icon.name: "go-next"
                            enabled: !rep.plasmoidRoot.busy
                            PlasmaComponents3.ToolTip.visible: hovered
                            PlasmaComponents3.ToolTip.text: "Next wallpaper"
                            onClicked: rep.plasmoidRoot.postApi("/api/next", {}, true)
                        }
                    }

                    RowLayout {
                        Layout.fillWidth: true
                        spacing: Kirigami.Units.smallSpacing

                        PlasmaComponents3.Button {
                            Layout.preferredHeight: 34
                            font.pointSize: rep.metaPt
                            enabled: !!rep.currentWp && !rep.plasmoidRoot.busy
                            text: {
                                const w = rep.currentWp;
                                const up = w ? Number(w.upvotes || 0) : 0;
                                return up > 0 ? ("👍 " + up) : "👍 Like";
                            }
                            onClicked: {
                                rep.plasmoidRoot.postApi("/api/vote", {vote: 1, reason: chatReasonField.text.trim()}, false);
                                chatReasonField.text = "";
                            }
                        }

                        PlasmaComponents3.Button {
                            Layout.preferredHeight: 34
                            font.pointSize: rep.metaPt
                            enabled: !!rep.currentWp && !rep.plasmoidRoot.busy
                            text: "👎"
                            PlasmaComponents3.ToolTip.text: "Never show again & skip"
                            PlasmaComponents3.ToolTip.visible: hovered
                            onClicked: {
                                rep.plasmoidRoot.postApi("/api/vote", {vote: -1, reason: chatReasonField.text.trim()}, true);
                                chatReasonField.text = "";
                            }
                        }

                        PlasmaComponents3.TextField {
                            id: chatReasonField
                            Layout.fillWidth: true
                            Layout.preferredHeight: 34
                            font.pointSize: rep.metaPt
                            enabled: !!rep.currentWp && !rep.plasmoidRoot.busy
                            placeholderText: "Why? (optional learning note)"
                            onAccepted: {
                                rep.plasmoidRoot.postApi("/api/vote", {vote: 1, reason: text.trim()}, false);
                                text = "";
                            }
                        }
                    }
                }
            }
        }

        // ---- Inline Settings View (full height, no scroll) ----
        ColumnLayout {
            id: settingsCol
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: parent.top
            anchors.margins: Kirigami.Units.mediumSpacing
            visible: rep.plasmoidRoot.activeTab === "settings"
            spacing: Kirigami.Units.smallSpacing

            Kirigami.FormLayout {
                Layout.fillWidth: true

                PlasmaComponents3.SpinBox {
                    id: intervalSpin
                    Kirigami.FormData.label: "Interval (min):"
                    font.pointSize: rep.bodyPt
                    editable: true
                    from: 1
                    to: 1440
                    value: 15
                }

                PlasmaComponents3.SpinBox {
                    id: fadeSpin
                    Kirigami.FormData.label: "Fade (ms):"
                    font.pointSize: rep.bodyPt
                    editable: true
                    from: 200
                    to: 8000
                    stepSize: 200
                    value: 1800
                }

                PlasmaComponents3.CheckBox {
                    id: smoothThemeCheck
                    text: "Gradual ambient color drift (~20s)"
                    font.pointSize: rep.bodyPt
                    checked: true
                    PlasmaComponents3.ToolTip.visible: hovered
                    PlasmaComponents3.ToolTip.text: "Gently steps system colors in OKLCH over ~20 seconds in the background after each wallpaper change (same dark/light mode)."
                }

                PlasmaComponents3.TextField {
                    id: localDirsField
                    Kirigami.FormData.label: "Local folders:"
                    Layout.fillWidth: true
                    font.pointSize: rep.bodyPt
                    placeholderText: "~/Pictures/Wallpapers"
                }

                PlasmaComponents3.CheckBox {
                    id: ollamaCheck
                    text: "Use local Ollama fallback"
                    font.pointSize: rep.bodyPt
                    checked: true
                }

                PlasmaComponents3.ComboBox {
                    id: llmProviderCombo
                    Kirigami.FormData.label: "AI Curator:"
                    model: ["Gemini (default)", "Anthropic", "OpenAI / OpenRouter", "Ollama (local)", "Auto"]
                }

                PlasmaComponents3.CheckBox {
                    id: visionCheck
                    text: "Vision-vet candidates (2x2 contact sheet)"
                    font.pointSize: rep.bodyPt
                    checked: true
                }

                PlasmaComponents3.CheckBox {
                    id: aiWallpapersCheck
                    text: "Mix AI-generated wallpapers with real photos"
                    font.pointSize: rep.bodyPt
                    checked: false
                    PlasmaComponents3.ToolTip.visible: hovered
                    PlasmaComponents3.ToolTip.text: "Uses your Gemini (or OpenAI) key to generate custom wallpapers matching your theme and time of day alongside real photos."
                }

                PlasmaComponents3.CheckBox {
                    id: gtk4Check
                    text: "Sync GTK4 accent CSS"
                    font.pointSize: rep.bodyPt
                    checked: true
                }

                PlasmaComponents3.CheckBox {
                    id: alacrittyCheck
                    text: "Write Alacritty color snippet"
                    font.pointSize: rep.bodyPt
                }

                PlasmaComponents3.CheckBox {
                    id: konsoleCheck
                    text: "Write Konsole colorscheme"
                    font.pointSize: rep.bodyPt
                }
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: Kirigami.Units.smallSpacing

                PlasmaComponents3.Button {
                    Layout.fillWidth: true
                    Layout.preferredHeight: 36
                    font.pointSize: rep.bodyPt
                    text: "Save Settings"
                    onClicked: {
                        const dirs = localDirsField.text.split(",").map(s => s.trim()).filter(s => s.length > 0);
                        const llmModels = ["gemini", "anthropic", "openai", "ollama", "auto"];
                        const chosenLlm = llmModels[llmProviderCombo.currentIndex] || "gemini";
                        const chosenInterval = rep.spinBoxValue(intervalSpin);
                        const chosenFade = rep.spinBoxValue(fadeSpin);
                        rep.plasmoidRoot.postApi("/api/config", {
                            interval_minutes: chosenInterval,
                            fade_duration_ms: chosenFade,
                            smooth_theme_transition: smoothThemeCheck.checked,
                            local_wallpaper_dirs: dirs.length > 0 ? dirs : ["~/Pictures/Wallpapers"],
                            ollama_enabled: ollamaCheck.checked,
                            llm_provider: chosenLlm,
                            vision_vetting_enabled: visionCheck.checked,
                            ai_wallpapers_enabled: aiWallpapersCheck.checked,
                            sync_gtk4_accent: gtk4Check.checked,
                            sync_alacritty: alacrittyCheck.checked,
                            sync_konsole: konsoleCheck.checked
                        }, false, function() {
                            rep.plasmoidRoot.activeTab = "chat";
                        });
                    }
                }

                PlasmaComponents3.Button {
                    Layout.preferredHeight: 36
                    font.pointSize: rep.bodyPt
                    text: "Restore Desktop"
                    onClicked: rep.plasmoidRoot.postApi("/api/restore", {}, false)
                }
            }

            Kirigami.Separator {
                Layout.fillWidth: true
            }

            PlasmaComponents3.Label {
                text: "AI Curator API Keys (KWallet)"
                font.pointSize: rep.bodyPt
                font.weight: Font.DemiBold
            }

            Repeater {
                model: ["gemini", "anthropic", "openai"]
                delegate: RowLayout {
                    required property string modelData
                    Layout.fillWidth: true
                    spacing: Kirigami.Units.smallSpacing

                    readonly property bool hasKey: {
                        const ls = rep.plasmoidRoot.llmStatus || ({});
                        const keys = ls.llm_keys || ({});
                        return !!keys[modelData];
                    }

                    PlasmaComponents3.Label {
                        Layout.preferredWidth: 96
                        font.pointSize: rep.bodyPt
                        text: modelData.charAt(0).toUpperCase() + modelData.slice(1)
                    }

                    PlasmaComponents3.TextField {
                        id: llmKeyInput
                        Layout.fillWidth: true
                        Layout.preferredHeight: 32
                        font.pointSize: rep.metaPt
                        echoMode: TextInput.Password
                        placeholderText: parent.hasKey ? "Stored in KWallet (enter to replace)" : "Optional AI API key"
                    }

                    PlasmaComponents3.Button {
                        Layout.preferredHeight: 32
                        font.pointSize: rep.metaPt
                        text: "Save"
                        onClicked: {
                            if (llmKeyInput.text.trim().length > 0) {
                                rep.plasmoidRoot.postApi("/api/key", {provider: modelData, key: llmKeyInput.text.trim()}, false, function(res) {
                                    if (res && res.llm) {
                                        rep.plasmoidRoot.llmStatus = res.llm;
                                    }
                                    llmKeyInput.text = "";
                                });
                            }
                        }
                    }

                    PlasmaComponents3.Button {
                        Layout.preferredHeight: 32
                        font.pointSize: rep.metaPt
                        text: "Clear"
                        onClicked: {
                            rep.plasmoidRoot.postApi("/api/key", {provider: modelData, key: ""}, false, function(res) {
                                if (res && res.llm) {
                                    rep.plasmoidRoot.llmStatus = res.llm;
                                }
                                llmKeyInput.text = "";
                            });
                        }
                    }
                }
            }

            Kirigami.Separator {
                Layout.fillWidth: true
            }

            PlasmaComponents3.Label {
                text: "Wallpaper Provider API Keys (KWallet)"
                font.pointSize: rep.bodyPt
                font.weight: Font.DemiBold
            }

            Repeater {
                model: ["unsplash", "pexels", "pixabay", "wallhaven"]
                delegate: RowLayout {
                    required property string modelData
                    Layout.fillWidth: true
                    spacing: Kirigami.Units.smallSpacing

                    readonly property bool hasKey: {
                        const list = rep.plasmoidRoot.providerList || [];
                        for (let i = 0; i < list.length; i++) {
                            if (list[i].name === modelData) {
                                return !!list[i].has_key;
                            }
                        }
                        return false;
                    }

                    PlasmaComponents3.Label {
                        Layout.preferredWidth: 96
                        font.pointSize: rep.bodyPt
                        text: modelData.charAt(0).toUpperCase() + modelData.slice(1)
                    }

                    PlasmaComponents3.TextField {
                        id: keyInput
                        Layout.fillWidth: true
                        Layout.preferredHeight: 32
                        font.pointSize: rep.metaPt
                        echoMode: TextInput.Password
                        placeholderText: parent.hasKey ? "Stored in KWallet (enter to replace)" : "Optional API key"
                    }

                    PlasmaComponents3.Button {
                        Layout.preferredHeight: 32
                        font.pointSize: rep.metaPt
                        text: "Save"
                        onClicked: {
                            if (keyInput.text.trim().length > 0) {
                                rep.plasmoidRoot.postApi("/api/key", {provider: modelData, key: keyInput.text.trim()}, false, function(res) {
                                    if (res && res.providers) {
                                        rep.plasmoidRoot.providerList = res.providers;
                                    }
                                    keyInput.text = "";
                                });
                            }
                        }
                    }

                    PlasmaComponents3.Button {
                        Layout.preferredHeight: 32
                        font.pointSize: rep.metaPt
                        text: "Clear"
                        onClicked: {
                            rep.plasmoidRoot.postApi("/api/key", {provider: modelData, key: ""}, false, function(res) {
                                if (res && res.providers) {
                                    rep.plasmoidRoot.providerList = res.providers;
                                }
                                keyInput.text = "";
                            });
                        }
                    }
                }
            }
        }
    }
}

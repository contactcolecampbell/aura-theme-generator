/*
    SPDX-License-Identifier: GPL-2.0-or-later
*/
import QtQuick
import QtQuick.Layouts
import QtQuick.Controls as QQC2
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
    // Follow the system font like every other Plasma popup (was 1.25x the system size).
    readonly property real bodyPt: Kirigami.Theme.defaultFont.pointSize
    readonly property real titlePt: Math.round(Kirigami.Theme.defaultFont.pointSize * 1.3)
    readonly property real metaPt: Kirigami.Theme.defaultFont.pointSize
    property bool addingTheme: false
    property var pendingThemeDelete: null // theme waiting for "Delete" confirmation
    property bool editingTheme: false // the active theme's Rename/Describe form is open
    property string themeEditError: ""
    readonly property bool activeIsCustom: !!(activeThemeObj && activeThemeObj.kind === "custom")

    // ---- Live music ----
    readonly property var music: plasmoidRoot.musicState
    readonly property var musicTrack: (music && music.track) ? music.track : null
    readonly property var musicMood: (music && music.mood) ? music.mood : null
    readonly property string musicStatus: music ? String(music.status || "") : ""
    readonly property bool musicOff: !!(music && music.enabled === false)
    readonly property bool activeIsMusic: !!(activeThemeObj && activeThemeObj.kind === "music")
    // `music` of the active theme (saved music themes), from the full theme list.
    readonly property var activeThemeMusic: (plasmoidRoot.activeThemeFull && plasmoidRoot.activeThemeFull.music)
                                            ? plasmoidRoot.activeThemeFull.music : null
    property bool musicSaveOpen: false // the card's inline "Save theme" drawer
    property bool musicSeedOpen: false // the idle row's "From Spotify URL" field

    // "Spotify", "YouTube Music", "YouTube", … from the player and track URL.
    function musicSourceLabel() {
        const m = music;
        if (!m) {
            return "";
        }
        const url = String((musicTrack && musicTrack.url) || "").toLowerCase();
        const player = String(m.player_name || "");
        const bus = String(m.player_bus || "").toLowerCase();
        if (bus.indexOf("spotify") >= 0 || player.toLowerCase() === "spotify" || url.indexOf("spotify.com") >= 0) {
            return "Spotify";
        }
        if (url.indexOf("music.youtube.com") >= 0) {
            return "YouTube Music";
        }
        if (url.indexOf("youtube.com") >= 0 || url.indexOf("youtu.be") >= 0) {
            return "YouTube";
        }
        if (url.indexOf("bandcamp.com") >= 0) {
            return "Bandcamp";
        }
        if (url.indexOf("soundcloud.com") >= 0) {
            return "SoundCloud";
        }
        if (player) {
            return player.charAt(0).toUpperCase() + player.slice(1);
        }
        const tier = String(m.source_tier || "");
        return tier ? tier.charAt(0).toUpperCase() + tier.slice(1).replace(/_/g, " ") : "";
    }

    // "Artist · Spotify", prefixed with "Paused" or "Listening…" when that is the state.
    function musicSubtitle() {
        const parts = [];
        if (musicStatus === "paused_grace") {
            parts.push("Paused");
        } else if (musicStatus === "settling") {
            parts.push("Listening…");
        }
        if (musicTrack && musicTrack.artist) {
            parts.push(String(musicTrack.artist));
        }
        const src = musicSourceLabel();
        if (src) {
            parts.push(src);
        }
        return parts.join(" · ");
    }

    // One line for the header tooltip and the Chat tab: "♪ Title · Mood".
    function musicSummary() {
        if (plasmoidRoot.musicNotice !== "") {
            return plasmoidRoot.musicNotice;
        }
        if (musicOff) {
            return "Live music is off";
        }
        if (!plasmoidRoot.musicLive) {
            return musicStatus === "ignored" ? "Ignoring what plays now" : "Live music idle";
        }
        const title = (musicTrack && musicTrack.title) ? String(musicTrack.title) : "Live music";
        const mood = (musicMood && musicMood.label) ? (" · " + musicMood.label) : "";
        return "♪ " + title + mood + (musicStatus === "paused_grace" ? " · Paused" : "");
    }

    // A mood value (0…1) clamped for the bars; missing values read as 0.
    function moodValue(key) {
        const v = musicMood ? Number(musicMood[key]) : NaN;
        return isNaN(v) ? 0 : Math.max(0, Math.min(1, v));
    }

    function openMusicSave() {
        const mood = (musicMood && musicMood.label) ? String(musicMood.label) : "";
        musicSaveName.text = mood;
        musicSaveMode.currentIndex = 0;
        musicSaveOpen = true;
        musicSaveName.forceActiveFocus();
        musicSaveName.selectAll();
    }

    // From the Chat tab: switch to Controls and open the card's Save drawer.
    function saveMusicFromChat() {
        plasmoidRoot.activeTab = "controls";
        Qt.callLater(openMusicSave);
    }

    property int nowTickSec: Math.floor(Date.now() / 1000)

    // "ai_gen" -> "AI generated", "unsplash" -> "Unsplash"
    function sourceLabel(raw) {
        const s = String(raw || "");
        if (s === "ai_gen") {
            return "AI generated";
        }
        if (s === "nasa") {
            return "NASA";
        }
        return s.charAt(0).toUpperCase() + s.slice(1);
    }

    function escapeMarkup(raw) {
        return String(raw || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
    }

    // The wallpaper's own page: a web page for online photos, the file for local ones.
    function pageUrl(w) {
        const url = String((w && w.source_url) || "");
        const local = !!w && w.source === "local" && url.startsWith("file://");
        return (local || /^https?:\/\//i.test(url)) ? url : "";
    }

    // StyledText for a LinkLabel: `text`, linked to the wallpaper's page when it has one.
    function pageLink(w, text) {
        const url = pageUrl(w).replace(/"/g, "%22");
        return url ? ("<a href=\"" + url + "\">" + escapeMarkup(text) + "</a>") : escapeMarkup(text);
    }

    // "tokyo, tachikawa, tachikawa station, night" -> "Tokyo · Tachikawa Station · Night"
    function prettyTitle(raw) {
        const s = String(raw || "").trim();
        if (s.indexOf(",") < 0 || s !== s.toLowerCase()) {
            return s; // only tidy lowercase tag lists; keep real titles as written
        }
        const tags = s.split(",").map(t => t.trim()).filter(t => t.length > 0);
        const kept = tags.filter((t, i) => !tags.some((o, j) => j !== i && o.length > t.length && o.toLowerCase().indexOf(t.toLowerCase()) >= 0));
        return kept.slice(0, 3).map(t => t.replace(/\b\w/g, c => c.toUpperCase())).join(" · ");
    }

    Plasmoid.backgroundHints: inPanel ? PlasmaCore.Types.NoBackground : PlasmaCore.Types.DefaultBackground
    collapseMarginsHint: true
    // One stable size for every tab (it used to jump between ~630 and ~800 px); lists and the
    // preview stretch to fill it instead.
    Layout.minimumWidth: Kirigami.Units.gridUnit * 27
    Layout.preferredWidth: Kirigami.Units.gridUnit * 30
    Layout.minimumHeight: Kirigami.Units.gridUnit * 30
    Layout.preferredHeight: Kirigami.Units.gridUnit * 37

    Timer {
        interval: 15000
        repeat: true
        running: rep.visible
        onTriggered: rep.nowTickSec = Math.floor(Date.now() / 1000)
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
        const forced = st.solar.mode && String(st.solar.mode) !== "auto";
        const nextLbl = st.solar.next_transition_label ? (" · " + st.solar.next_transition_label) : "";
        return capPhase + (forced ? " · " + mode : "") + nextLbl + " · " + countdownLabel();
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
        const driftMode = st.theme_drift_mode ? String(st.theme_drift_mode).toLowerCase() : (st.smooth_theme_transition === false ? "off" : "fast");
        const driftIdx = ["off", "fast", "continuous"].indexOf(driftMode);
        if (driftIdx >= 0 && driftCombo.currentIndex !== driftIdx) {
            driftCombo.currentIndex = driftIdx;
        }
    }

    Connections {
        target: rep.plasmoidRoot
        function onAuraStateChanged() {
            rep.syncControlsFromState();
        }
        function onMusicLiveChanged() {
            if (!rep.plasmoidRoot.musicLive) {
                rep.musicSaveOpen = false;
            }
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
                    font: Kirigami.Theme.smallFont
                    opacity: 0.78
                    elide: Text.ElideRight
                }

                // Live music on a music theme: a quiet note beside the solar line (details on hover),
                // so the subtitle itself stays short and never clips.
                Kirigami.Icon {
                    visible: rep.plasmoidRoot.musicLive
                    implicitWidth: Kirigami.Units.iconSizes.small
                    implicitHeight: Kirigami.Units.iconSizes.small
                    source: "music-note-16th"
                    isMask: true
                    color: Kirigami.Theme.textColor
                    opacity: rep.musicStatus === "paused_grace" ? 0.45 : 0.78

                    HoverHandler { id: headerMusicHover }
                    PlasmaComponents3.ToolTip.visible: headerMusicHover.hovered
                    PlasmaComponents3.ToolTip.text: rep.musicSummary()
                }

                PlasmaComponents3.ToolButton {
                    icon.name: "configure"
                    text: "Configure Aura…"
                    display: QQC2.AbstractButton.IconOnly
                    PlasmaComponents3.ToolTip.text: text
                    PlasmaComponents3.ToolTip.visible: hovered
                    onClicked: Plasmoid.internalAction("configure").trigger()
                }
            }

            PlasmaComponents3.TabBar {
                Layout.fillWidth: true
                readonly property var tabIds: ["chat", "saved", "controls", "settings"]
                currentIndex: Math.max(0, tabIds.indexOf(rep.plasmoidRoot.activeTab))

                PlasmaComponents3.TabButton {
                    text: "Chat"
                    onClicked: rep.plasmoidRoot.activeTab = "chat"
                }
                PlasmaComponents3.TabButton {
                    text: {
                        const n = rep.plasmoidRoot.auraState
                                  ? Number(rep.plasmoidRoot.auraState.favorites_count || 0)
                                  : (rep.plasmoidRoot.savedWallpapers || []).length;
                        return n > 0 ? ("Saved (" + n + ")") : "Saved";
                    }
                    onClicked: rep.plasmoidRoot.activeTab = "saved"
                }
                PlasmaComponents3.TabButton {
                    text: "Controls"
                    onClicked: rep.plasmoidRoot.activeTab = "controls"
                }
            }
        }
    }

    Item {
        id: body
        anchors.fill: parent

        // Undo for "Never show": visible on every tab for 10 seconds after a ban.
        Kirigami.InlineMessage {
            id: undoBar
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: parent.top
            anchors.margins: Kirigami.Units.mediumSpacing
            visible: rep.plasmoidRoot.lastBan !== null
            type: Kirigami.MessageType.Information
            text: rep.plasmoidRoot.lastBan
                  ? ("Won't show “" + (rep.prettyTitle(rep.plasmoidRoot.lastBan.title) || "that wallpaper") + "” again")
                  : ""
            actions: [
                Kirigami.Action {
                    text: "Undo"
                    icon.name: "edit-undo-symbolic"
                    onTriggered: rep.plasmoidRoot.undoBan()
                }
            ]
        }

        readonly property real tabTop: Kirigami.Units.mediumSpacing + (undoBar.visible ? undoBar.height + Kirigami.Units.mediumSpacing : 0)

        // ---- Controls ----
        ColumnLayout {
            id: mainCol
            anchors.fill: parent
            anchors.topMargin: body.tabTop
            anchors.leftMargin: Kirigami.Units.mediumSpacing
            anchors.rightMargin: Kirigami.Units.mediumSpacing
            anchors.bottomMargin: Kirigami.Units.mediumSpacing
            visible: rep.plasmoidRoot.activeTab === "controls"
            spacing: Kirigami.Units.largeSpacing

            // Wallpaper preview: takes whatever height the rest of the tab leaves
            Rectangle {
                id: previewFrame
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.minimumHeight: Kirigami.Units.gridUnit * 6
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
                    sourceSize: Qt.size(1280, 800) // decode small; wallpapers can be 5000+ px wide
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
                        text: (rep.currentWp && rep.currentWp.title) ? rep.prettyTitle(rep.currentWp.title) : "No active wallpaper"
                        font.pointSize: rep.titlePt
                        font.weight: Font.DemiBold
                        elide: Text.ElideRight
                    }

                    LinkLabel {
                        Layout.fillWidth: true
                        font.pointSize: rep.metaPt
                        opacity: 0.85
                        text: {
                            const w = rep.currentWp;
                            if (!w) {
                                return "";
                            }
                            const src = rep.sourceLabel(w.source);
                            const credit = (w.author && w.author !== src) ? (w.author + " · " + src) : src;
                            const lic = w.license ? (" (" + w.license + ")") : "";
                            return rep.pageLink(w, credit) + rep.escapeMarkup(lic);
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

            // Now Playing & Mood: only on Live Music or a saved theme that follows music.
            ColumnLayout {
                id: musicCard
                Layout.fillWidth: true
                visible: rep.activeIsMusic || !!(rep.activeThemeMusic && rep.activeThemeMusic.react_to_music)
                spacing: Kirigami.Units.smallSpacing

                // Playing: artwork, track, mood, and the two actions.
                RowLayout {
                    Layout.fillWidth: true
                    visible: rep.plasmoidRoot.musicLive
                    spacing: Kirigami.Units.mediumSpacing

                    Rectangle {
                        id: musicArtBox
                        Layout.preferredWidth: Kirigami.Units.gridUnit * 3
                        Layout.preferredHeight: Kirigami.Units.gridUnit * 3
                        Layout.alignment: Qt.AlignTop
                        radius: Kirigami.Units.cornerRadius
                        color: Qt.rgba(0.5, 0.5, 0.5, 0.14)
                        clip: true

                        Image {
                            id: musicArt
                            anchors.fill: parent
                            source: (rep.musicTrack && rep.musicTrack.art_url) ? String(rep.musicTrack.art_url) : ""
                            sourceSize: Qt.size(128, 128)
                            fillMode: Image.PreserveAspectCrop
                            asynchronous: true
                            smooth: true
                            opacity: rep.musicStatus === "paused_grace" ? 0.55 : 1.0
                        }

                        Kirigami.Icon {
                            anchors.centerIn: parent
                            width: Kirigami.Units.iconSizes.medium
                            height: width
                            visible: musicArt.status !== Image.Ready
                            source: "media-album-cover-symbolic"
                            isMask: true
                            color: Kirigami.Theme.textColor
                            opacity: 0.45
                        }
                    }

                    ColumnLayout {
                        Layout.fillWidth: true
                        spacing: 2

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: Kirigami.Units.smallSpacing

                            PlasmaComponents3.Label {
                                Layout.fillWidth: true
                                text: (rep.musicTrack && rep.musicTrack.title) ? String(rep.musicTrack.title) : "Live music"
                                font.weight: Font.DemiBold
                                elide: Text.ElideRight
                            }

                            Rectangle {
                                visible: !!(rep.music && rep.music.dsp && rep.music.dsp.active)
                                implicitWidth: dspLabel.implicitWidth + Kirigami.Units.smallSpacing * 2
                                implicitHeight: dspLabel.implicitHeight + 2
                                radius: height / 2
                                color: Qt.rgba(Kirigami.Theme.highlightColor.r, Kirigami.Theme.highlightColor.g,
                                               Kirigami.Theme.highlightColor.b, 0.18)

                                PlasmaComponents3.Label {
                                    id: dspLabel
                                    anchors.centerIn: parent
                                    text: "Live DSP"
                                    font: Kirigami.Theme.smallFont
                                    opacity: 0.85
                                }

                                HoverHandler { id: dspHover }
                                PlasmaComponents3.ToolTip.visible: dspHover.hovered
                                PlasmaComponents3.ToolTip.text: "The mood also follows the sound itself (PipeWire)"
                            }
                        }

                        PlasmaComponents3.Label {
                            Layout.fillWidth: true
                            visible: text !== ""
                            text: rep.musicSubtitle()
                            font: Kirigami.Theme.smallFont
                            opacity: 0.7
                            elide: Text.ElideRight
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: Kirigami.Units.mediumSpacing

                            PlasmaComponents3.Label {
                                Layout.fillWidth: true
                                text: (rep.musicMood && rep.musicMood.label) ? String(rep.musicMood.label) : "Reading the mood…"
                                font: Kirigami.Theme.smallFont
                                opacity: (rep.musicMood && rep.musicMood.label) ? 0.9 : 0.55
                                elide: Text.ElideRight
                            }
                            MoodBar { label: "Energy"; value: rep.moodValue("energy") }
                            MoodBar { label: "Valence"; value: rep.moodValue("valence") }
                            MoodBar { label: "Warmth"; value: rep.moodValue("warmth") }
                        }
                    }

                    ColumnLayout {
                        Layout.alignment: Qt.AlignTop
                        spacing: 0

                        PlasmaComponents3.ToolButton {
                            Layout.fillWidth: true
                            icon.name: "document-save-symbolic"
                            text: "Save theme"
                            checked: rep.musicSaveOpen // shown pressed while the drawer is open
                            PlasmaComponents3.ToolTip.text: "Keep this look as a theme of its own"
                            PlasmaComponents3.ToolTip.visible: hovered
                            onClicked: rep.musicSaveOpen ? (rep.musicSaveOpen = false) : rep.openMusicSave()
                        }
                        PlasmaComponents3.ToolButton {
                            Layout.fillWidth: true
                            icon.name: "dialog-cancel-symbolic"
                            text: "Not music"
                            opacity: 0.75
                            PlasmaComponents3.ToolTip.text: "Stop following this source, channel or artist (you can undo)"
                            PlasmaComponents3.ToolTip.visible: hovered
                            onClicked: rep.plasmoidRoot.ignoreCurrentMusic()
                        }
                    }
                }

                // Inline "Save theme" drawer: a name and whether the theme keeps following music.
                ColumnLayout {
                    id: musicSaveDrawer
                    Layout.fillWidth: true
                    visible: rep.musicSaveOpen && rep.plasmoidRoot.musicLive
                    spacing: Kirigami.Units.smallSpacing

                    function save() {
                        rep.plasmoidRoot.saveMusicTheme(musicSaveName.text,
                                                        musicSaveMode.currentIndex === 1 ? "linked" : "snapshot",
                                                        musicSaveMode.currentIndex === 1);
                        rep.musicSaveOpen = false;
                    }

                    RowLayout {
                        Layout.fillWidth: true
                        spacing: Kirigami.Units.smallSpacing

                        PlasmaComponents3.TextField {
                            id: musicSaveName
                            Layout.fillWidth: true
                            maximumLength: 40
                            placeholderText: "Name, e.g. Night Drive"
                            onAccepted: musicSaveDrawer.save()
                        }
                        PlasmaComponents3.ComboBox {
                            id: musicSaveMode
                            implicitWidth: Kirigami.Units.gridUnit * 8.5 // fixed: avoids an implicitWidth binding loop
                            model: ["Snapshot", "Follow live music"]
                        }
                        PlasmaComponents3.Button {
                            icon.name: "dialog-ok-apply"
                            text: "Save"
                            onClicked: musicSaveDrawer.save()
                        }
                        PlasmaComponents3.ToolButton {
                            icon.name: "dialog-cancel"
                            text: "Cancel"
                            display: QQC2.AbstractButton.IconOnly
                            PlasmaComponents3.ToolTip.text: text
                            PlasmaComponents3.ToolTip.visible: hovered
                            onClicked: rep.musicSaveOpen = false
                        }
                    }

                    PlasmaComponents3.Label {
                        Layout.fillWidth: true
                        font: Kirigami.Theme.smallFont
                        opacity: 0.65
                        elide: Text.ElideRight
                        text: musicSaveMode.currentIndex === 1
                              ? "Keeps this style and shifts with whatever you play next."
                              : "Keeps this mood exactly as it is now."
                    }
                }

                // Idle or off: one quiet line.
                RowLayout {
                    Layout.fillWidth: true
                    visible: !rep.plasmoidRoot.musicLive
                    spacing: Kirigami.Units.smallSpacing

                    Kirigami.Icon {
                        implicitWidth: Kirigami.Units.iconSizes.small
                        implicitHeight: Kirigami.Units.iconSizes.small
                        source: "music-note-16th"
                        isMask: true
                        color: Kirigami.Theme.textColor
                        opacity: 0.45
                    }

                    PlasmaComponents3.Label {
                        Layout.fillWidth: true
                        font: Kirigami.Theme.smallFont
                        opacity: 0.7
                        elide: Text.ElideRight
                        text: rep.musicOff ? "Live music is turned off in Settings"
                              : (rep.musicStatus === "ignored"
                                 ? "Ignoring what plays now — play something else to follow it"
                                 : "Waiting for live music — play Spotify, YouTube Music, or a music stream")
                    }

                    PlasmaComponents3.ToolButton {
                        visible: rep.musicOff
                        icon.name: "configure"
                        text: "Settings…"
                        font: Kirigami.Theme.smallFont
                        onClicked: Plasmoid.internalAction("configure").trigger()
                    }

                    PlasmaComponents3.ToolButton {
                        visible: !rep.musicOff && !!(rep.music && (rep.music.spotify_connected || rep.music.spotify_client_id_set))
                        icon.name: "link-symbolic"
                        text: "From Spotify URL"
                        font: Kirigami.Theme.smallFont
                        checked: rep.musicSeedOpen // shown pressed while the field is open
                        onClicked: {
                            rep.musicSeedOpen = !rep.musicSeedOpen;
                            if (rep.musicSeedOpen) {
                                musicSeedUrl.forceActiveFocus();
                            }
                        }
                    }
                }

                // Seed a theme from a Spotify playlist or album link.
                RowLayout {
                    id: musicSeedRow
                    Layout.fillWidth: true
                    visible: rep.musicSeedOpen && !rep.plasmoidRoot.musicLive && !rep.musicOff
                    spacing: Kirigami.Units.smallSpacing

                    readonly property bool valid: /^(https?:\/\/open\.spotify\.com\/|spotify:)(.*)(playlist|album)/.test(musicSeedUrl.text.trim())

                    function seed() {
                        if (!valid) {
                            return;
                        }
                        rep.plasmoidRoot.seedMusicTheme(musicSeedUrl.text, "", "snapshot");
                        musicSeedUrl.text = "";
                        rep.musicSeedOpen = false;
                    }

                    PlasmaComponents3.TextField {
                        id: musicSeedUrl
                        Layout.fillWidth: true
                        placeholderText: "https://open.spotify.com/playlist/…"
                        onAccepted: musicSeedRow.seed()
                    }
                    PlasmaComponents3.Button {
                        icon.name: "list-add"
                        text: "Create theme"
                        enabled: musicSeedRow.valid
                        onClicked: musicSeedRow.seed()
                    }
                }

                Kirigami.InlineMessage {
                    Layout.fillWidth: true
                    visible: rep.plasmoidRoot.lastMusicIgnore !== null
                    type: Kirigami.MessageType.Information
                    text: rep.plasmoidRoot.lastMusicIgnore
                          ? ("Not treating " + rep.plasmoidRoot.lastMusicIgnore.label + " as music")
                          : ""
                    actions: [
                        Kirigami.Action {
                            text: "Undo"
                            icon.name: "edit-undo-symbolic"
                            onTriggered: rep.plasmoidRoot.unignoreMusicSource(rep.plasmoidRoot.lastMusicIgnore.id)
                        }
                    ]
                }

                PlasmaComponents3.Label {
                    Layout.fillWidth: true
                    visible: rep.plasmoidRoot.musicNotice !== "" && rep.plasmoidRoot.lastMusicIgnore === null
                    text: rep.plasmoidRoot.musicNotice
                    font: Kirigami.Theme.smallFont
                    opacity: 0.75
                    elide: Text.ElideRight
                }
            }

            // (The "Why?" note with Save / Never show used to sit here too. Cole, 2026-12-04: keep it
            // on the Chat tab only.)

            // (A "Refine <theme>…" box used to sit here. Cole found it redundant with the Chat tab,
            // 2026-12-04: steering a theme happens there. `aura steer` and /api/steer still work.)

            // (The theme's steering notes, i.e. your chat requests, used to show here as chips. Cole found
            // them cluttering Controls, 2026-12-04; they live in the Chat tab's history instead.)

            // Theme Pills (★ Favorites, ✦ Discover, Custom Themes)
            Flow {
                Layout.fillWidth: true
                spacing: Kirigami.Units.smallSpacing

                Repeater {
                    model: rep.plasmoidRoot.auraState ? (rep.plasmoidRoot.auraState.themes || []) : []
                    delegate: Kirigami.Chip {
                        required property var modelData
                        text: modelData.name
                        // Live Music gets a note; saved themes that follow music get a quieter one.
                        icon.name: modelData.kind === "favorites" ? "starred-symbolic"
                                   : (modelData.kind === "discover" ? "tools-wizard"
                                   : (modelData.kind === "music" ? "music-note-16th"
                                   : ((modelData.music && (modelData.music.react_to_music || modelData.music.source_type))
                                      ? "emblem-music-symbolic" : "")))
                        checkable: true
                        checked: !!modelData.is_active
                        closable: modelData.kind === "custom"
                        onClicked: {
                            rep.editingTheme = false;
                            rep.plasmoidRoot.postApi("/api/theme", {prompt: modelData.slug}, true);
                        }
                        onRemoved: rep.pendingThemeDelete = modelData // asks first, see below
                        PlasmaComponents3.ToolTip.text: modelData.description || ""
                        PlasmaComponents3.ToolTip.visible: hovered && !!modelData.description
                    }
                }

                Kirigami.Chip {
                    text: "New theme"
                    icon.name: "list-add"
                    checkable: false
                    closable: false
                    onClicked: rep.addingTheme = true
                }
            }

            RowLayout {
                Layout.fillWidth: true
                visible: rep.addingTheme
                spacing: Kirigami.Units.smallSpacing

                PlasmaComponents3.TextField {
                    id: newThemeField
                    Layout.fillWidth: true
                    placeholderText: "Name the theme… e.g. Skiing, Cyberpunk, Dogs"
                    onAccepted: createBtn.clicked()
                }
                PlasmaComponents3.Button {
                    id: createBtn
                    text: "Create"
                    onClicked: {
                        if (newThemeField.text.trim().length > 0) {
                            rep.plasmoidRoot.postApi("/api/theme", {prompt: newThemeField.text.trim()}, true);
                        }
                        newThemeField.text = "";
                        rep.addingTheme = false;
                    }
                }
            }

            // The active theme's description (Aura writes one from the chat unless you wrote your own),
            // with Rename/Describe. The name is only a label; what the theme shows comes from the chat.
            RowLayout {
                Layout.fillWidth: true
                visible: rep.activeIsCustom && !rep.editingTheme
                spacing: Kirigami.Units.smallSpacing

                PlasmaComponents3.Label {
                    Layout.fillWidth: true
                    text: {
                        const t = rep.activeThemeObj;
                        if (t && t.description) {
                            return t.description;
                        }
                        // Descriptions are written by the AI model. Without one nothing is being
                        // written, so say what the theme searches for instead of a promise.
                        const llm = rep.plasmoidRoot.llmStatus || ({});
                        if (String(llm.active_provider || "") === "none") {
                            return (t && t.prompt) ? "Looking for: " + t.prompt : "";
                        }
                        return "Aura is writing a description…";
                    }
                    font.pointSize: rep.metaPt
                    opacity: (rep.activeThemeObj && rep.activeThemeObj.description) ? 0.8 : 0.55
                    wrapMode: Text.WordWrap
                    maximumLineCount: 2
                    elide: Text.ElideRight
                }

                PlasmaComponents3.ToolButton {
                    icon.name: "document-edit-symbolic"
                    text: "Rename or describe this theme"
                    display: QQC2.AbstractButton.IconOnly
                    PlasmaComponents3.ToolTip.text: text
                    PlasmaComponents3.ToolTip.visible: hovered
                    onClicked: {
                        themeNameField.text = rep.activeThemeObj.name || "";
                        themeDescField.text = rep.activeThemeObj.description || "";
                        themeMusicReactCheck.checked = !!(rep.activeThemeMusic && rep.activeThemeMusic.react_to_music);
                        rep.themeEditError = "";
                        rep.editingTheme = true;
                        themeNameField.forceActiveFocus();
                    }
                }
            }

            ColumnLayout {
                id: themeEditor
                Layout.fillWidth: true
                visible: rep.activeIsCustom && rep.editingTheme
                spacing: Kirigami.Units.smallSpacing

                function save() {
                    const slug = rep.activeThemeObj.slug;
                    const wasReact = !!(rep.activeThemeMusic && rep.activeThemeMusic.react_to_music);
                    if (themeMusicReactCheck.checked !== wasReact) {
                        rep.plasmoidRoot.setThemeMusicReact(slug, themeMusicReactCheck.checked);
                    }
                    rep.plasmoidRoot.postApi("/api/theme/edit", {
                        slug: slug,
                        name: themeNameField.text,
                        description: themeDescField.text
                    }, false, function(res) {
                        if (res && res.ok === false) {
                            rep.themeEditError = res.error || "Could not save the theme.";
                        } else {
                            rep.themeEditError = "";
                            rep.editingTheme = false;
                        }
                    });
                }

                RowLayout {
                    Layout.fillWidth: true
                    spacing: Kirigami.Units.smallSpacing

                    PlasmaComponents3.Label {
                        text: "Name"
                        opacity: 0.7
                    }
                    PlasmaComponents3.TextField {
                        id: themeNameField
                        Layout.fillWidth: true
                        font.pointSize: rep.bodyPt
                        maximumLength: 40
                        onAccepted: themeEditor.save()
                    }
                }

                PlasmaComponents3.TextArea {
                    id: themeDescField
                    Layout.fillWidth: true
                    Layout.preferredHeight: Kirigami.Units.gridUnit * 3.5
                    font.pointSize: rep.bodyPt
                    wrapMode: TextEdit.Wrap
                    placeholderText: "Describe it in your own words, or leave it empty and Aura writes one from your chat"
                }

                PlasmaComponents3.Label {
                    Layout.fillWidth: true
                    font.pointSize: rep.metaPt
                    opacity: 0.65
                    wrapMode: Text.WordWrap
                    text: {
                        const t = rep.activeThemeObj;
                        if (!t) {
                            return "";
                        }
                        const who = t.description_source === "user"
                            ? "This description is yours and guides the theme; empty it to let Aura write one."
                            : "Aura wrote this description from your chat; edit it to make it yours.";
                        return who + " Looking for: " + (t.prompt || "");
                    }
                }

                PlasmaComponents3.CheckBox {
                    id: themeMusicReactCheck
                    text: "React to live music mood"
                    PlasmaComponents3.ToolTip.text: rep.musicOff
                                                    ? "Live music is turned off in Settings; this takes effect once it is on."
                                                    : "While music plays, this theme's colors and picks lean toward its mood."
                    PlasmaComponents3.ToolTip.visible: hovered
                    PlasmaComponents3.ToolTip.delay: Kirigami.Units.toolTipDelay
                }

                PlasmaComponents3.Label {
                    Layout.fillWidth: true
                    visible: rep.themeEditError !== ""
                    text: rep.themeEditError
                    color: Kirigami.Theme.negativeTextColor
                    wrapMode: Text.WordWrap
                }

                RowLayout {
                    Layout.fillWidth: true
                    spacing: Kirigami.Units.smallSpacing

                    Item { Layout.fillWidth: true }

                    PlasmaComponents3.Button {
                        icon.name: "dialog-ok-apply"
                        text: "Save"
                        onClicked: themeEditor.save()
                    }
                    PlasmaComponents3.Button {
                        icon.name: "dialog-cancel"
                        text: "Cancel"
                        onClicked: {
                            rep.themeEditError = "";
                            rep.editingTheme = false;
                        }
                    }
                }
            }

            Kirigami.InlineMessage {
                Layout.fillWidth: true
                visible: rep.pendingThemeDelete !== null
                type: Kirigami.MessageType.Warning
                text: rep.pendingThemeDelete ? ("Delete the theme “" + rep.pendingThemeDelete.name + "”?") : ""
                actions: [
                    Kirigami.Action {
                        text: "Delete"
                        icon.name: "edit-delete-symbolic"
                        onTriggered: {
                            rep.plasmoidRoot.postApi("/api/delete_theme", {slug: rep.pendingThemeDelete.slug}, false);
                            rep.pendingThemeDelete = null;
                        }
                    },
                    Kirigami.Action {
                        text: "Cancel"
                        onTriggered: rep.pendingThemeDelete = null
                    }
                ]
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

            // Playback + appearance (two rows so nothing clips inside the popup width)
            RowLayout {
                Layout.fillWidth: true
                spacing: Kirigami.Units.smallSpacing

                PlasmaComponents3.ToolButton {
                    readonly property bool paused: !!(rep.plasmoidRoot.auraState && rep.plasmoidRoot.auraState.paused)
                    icon.name: paused ? "media-playback-start-symbolic" : "media-playback-pause-symbolic"
                    text: paused ? "Resume rotation" : "Pause for 1 hour"
                    display: QQC2.AbstractButton.IconOnly
                    PlasmaComponents3.ToolTip.text: text
                    PlasmaComponents3.ToolTip.visible: hovered
                    onClicked: rep.plasmoidRoot.postApi("/api/pause", {minutes: paused ? 0 : 60}, false)
                }

                PlasmaComponents3.ToolButton {
                    icon.name: "media-skip-forward-symbolic"
                    text: "Next"
                    onClicked: rep.plasmoidRoot.postApi("/api/next", {}, true)
                }

                Item { Layout.fillWidth: true }

                PlasmaComponents3.Label {
                    text: "Light/Dark"
                    opacity: 0.7
                }

                PlasmaComponents3.ComboBox {
                    id: solarCombo
                    implicitWidth: Kirigami.Units.gridUnit * 6 // fixed: avoids an implicitWidth binding loop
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

            RowLayout {
                Layout.fillWidth: true
                spacing: Kirigami.Units.smallSpacing

                PlasmaComponents3.Label {
                    text: "Tint"
                    opacity: 0.7
                }

                PlasmaComponents3.ComboBox {
                    id: tintCombo
                    implicitWidth: Kirigami.Units.gridUnit * 6 // fixed: avoids an implicitWidth binding loop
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

                Item { implicitWidth: Kirigami.Units.largeSpacing }

                PlasmaComponents3.Label {
                    text: "Drift"
                    opacity: 0.7
                }

                PlasmaComponents3.ComboBox {
                    id: driftCombo
                    implicitWidth: Kirigami.Units.gridUnit * 5 // fixed: avoids an implicitWidth binding loop
                    font.pointSize: rep.bodyPt
                    model: ["Off", "20s", "15m"]
                    onActivated: function(idx) {
                        const val = ["off", "fast", "continuous"][idx];
                        const cur = rep.plasmoidRoot.auraState ? String(rep.plasmoidRoot.auraState.theme_drift_mode || "fast") : "fast";
                        if (val && val !== cur) {
                            rep.plasmoidRoot.postApi("/api/drift", {mode: val}, false);
                        }
                    }
                }

                Item { Layout.fillWidth: true }
            }
        }

        // ---- Saved Wallpapers Gallery View ----
        ColumnLayout {
            id: savedCol
            anchors.fill: parent
            anchors.topMargin: body.tabTop
            anchors.leftMargin: Kirigami.Units.mediumSpacing
            anchors.rightMargin: Kirigami.Units.mediumSpacing
            anchors.bottomMargin: Kirigami.Units.mediumSpacing
            visible: rep.plasmoidRoot.activeTab === "saved"
            spacing: Kirigami.Units.smallSpacing

            property string themeFilter: "All themes"
            // Semi-hidden: the eye button swaps the gallery for wallpapers marked "Never show".
            property bool showHidden: false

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

                PlasmaComponents3.Label {
                    visible: savedCol.showHidden
                    Layout.fillWidth: true
                    text: "Never shown again (" + (rep.plasmoidRoot.hiddenWallpapers || []).length + ")"
                    elide: Text.ElideRight
                }

                PlasmaComponents3.ComboBox {
                    id: savedThemeFilter
                    visible: !savedCol.showHidden
                    implicitWidth: Kirigami.Units.gridUnit * 8 // fixed: avoids an implicitWidth binding loop
                    Layout.fillWidth: true
                    font.pointSize: rep.metaPt
                    model: savedCol.availableThemeNames
                    onActivated: function(idx) {
                        savedCol.themeFilter = String(savedCol.availableThemeNames[idx] || "All themes");
                    }
                }

                PlasmaComponents3.Button {
                    visible: !savedCol.showHidden
                    font.pointSize: rep.metaPt
                    checkable: true
                    checked: !!(rep.activeThemeObj && rep.activeThemeObj.kind === "favorites")
                    highlighted: checked
                    icon.name: "media-playlist-shuffle-symbolic"
                    text: "Rotate saved"
                    PlasmaComponents3.ToolTip.visible: hovered
                    PlasmaComponents3.ToolTip.text: "Switch Aura to cycle only Saved wallpapers"
                    onClicked: rep.plasmoidRoot.postApi("/api/theme", {prompt: "favorites"}, true)
                }

                PlasmaComponents3.ToolButton {
                    icon.name: "view-hidden-symbolic"
                    text: savedCol.showHidden ? "Back to Saved" : "Show wallpapers marked Never show"
                    display: QQC2.AbstractButton.IconOnly
                    checkable: true
                    checked: savedCol.showHidden
                    PlasmaComponents3.ToolTip.visible: hovered
                    PlasmaComponents3.ToolTip.text: text
                    onToggled: {
                        savedCol.showHidden = checked;
                        if (checked) {
                            rep.plasmoidRoot.fetchHidden();
                        }
                    }
                }

                PlasmaComponents3.ToolButton {
                    icon.name: "view-refresh"
                    PlasmaComponents3.ToolTip.visible: hovered
                    PlasmaComponents3.ToolTip.text: savedCol.showHidden ? "Refresh hidden wallpapers" : "Refresh saved wallpapers"
                    onClicked: savedCol.showHidden ? rep.plasmoidRoot.fetchHidden() : rep.plasmoidRoot.fetchFavorites()
                }
            }

            GridView {
                id: savedGrid
                Layout.fillWidth: true
                Layout.fillHeight: true
                clip: true
                cellWidth: Math.max(140, Math.floor((savedGrid.width - 12) / 2))
                cellHeight: 146
                model: savedCol.showHidden ? (rep.plasmoidRoot.hiddenWallpapers || []) : savedCol.filteredWallpapers
                PlasmaComponents3.ScrollBar.vertical: PlasmaComponents3.ScrollBar {}

                PlasmaComponents3.Label {
                    anchors.centerIn: parent
                    width: parent.width - 32
                    visible: savedGrid.count === 0
                    horizontalAlignment: Text.AlignHCenter
                    wrapMode: Text.WordWrap
                    font.pointSize: rep.bodyPt
                    opacity: 0.72
                    text: savedCol.showHidden
                          ? "Nothing hidden. Wallpapers you mark Never show appear here, so you can bring them back."
                          : "No saved wallpapers yet. Press Save on any wallpaper in Chat or Controls to keep it here."
                }

                delegate: Item {
                    id: savedTile
                    required property var modelData
                    readonly property bool hiddenItem: savedCol.showHidden
                    width: savedGrid.cellWidth
                    height: savedGrid.cellHeight

                    Rectangle {
                        id: savedCard
                        HoverHandler { id: tileHover }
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
                            sourceSize: Qt.size(640, 400) // tiles are ~250 px wide; don't decode the full image
                            fillMode: Image.PreserveAspectCrop
                            asynchronous: true
                            cache: false
                            smooth: true
                            opacity: savedTile.hiddenItem ? 0.55 : 1.0
                        }

                        Kirigami.Icon { // hidden wallpapers whose source had no thumbnail
                            anchors.centerIn: parent
                            width: Kirigami.Units.iconSizes.large
                            height: width
                            visible: savedTile.hiddenItem && !savedTile.modelData.thumb_url
                            source: "view-hidden-symbolic"
                            opacity: 0.5
                        }

                        MouseArea {
                            id: savedCardMouse
                            anchors.fill: parent
                            hoverEnabled: true
                            cursorShape: savedTile.hiddenItem ? Qt.ArrowCursor : Qt.PointingHandCursor
                            onClicked: {
                                if (!savedTile.hiddenItem) {
                                    rep.plasmoidRoot.applyWallpaperId(savedTile.modelData.id);
                                }
                            }
                        }

                        PlasmaComponents3.ToolTip.visible: savedCardMouse.containsMouse && !savedTile.hiddenItem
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
                                color: Kirigami.Theme.highlightedTextColor
                            }
                        }

                        // Top-right quick overlay actions (Source link & Remove from Saved)
                        Row {
                            anchors.top: parent.top
                            anchors.right: parent.right
                            anchors.margins: 6
                            spacing: 4
                            z: 2
                            visible: tileHover.hovered || savedTile.hiddenItem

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
                                    source: "internet-web-browser-symbolic"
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
                                color: rmBtnMouse.containsMouse
                                       ? (savedTile.hiddenItem ? Kirigami.Theme.highlightColor : Qt.rgba(0.75, 0.15, 0.15, 0.90))
                                       : Qt.rgba(0, 0, 0, 0.58)

                                Kirigami.Icon {
                                    anchors.centerIn: parent
                                    width: 14
                                    height: 14
                                    source: savedTile.hiddenItem ? "view-visible-symbolic" : "edit-delete-remove"
                                    isMask: true
                                    color: "#ffffff"
                                }

                                MouseArea {
                                    id: rmBtnMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: savedTile.hiddenItem
                                               ? rep.plasmoidRoot.unhideWallpaper(savedTile.modelData.id)
                                               : rep.plasmoidRoot.unfavoriteWallpaper(savedTile.modelData.id)
                                }

                                PlasmaComponents3.ToolTip.visible: rmBtnMouse.containsMouse
                                PlasmaComponents3.ToolTip.text: savedTile.hiddenItem
                                                                ? "Unhide: allow this wallpaper again"
                                                                : "Remove from Saved (does not ban)"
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
                                        text: rep.prettyTitle(savedTile.modelData.title) || ("#" + savedTile.modelData.id)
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

                                LinkLabel {
                                    Layout.fillWidth: true
                                    font.pointSize: Math.max(8, rep.metaPt - 2)
                                    color: "#e0e0e0"
                                    linkColor: "#ffffff"
                                    idleCursor: savedCardMouse.cursorShape
                                    text: {
                                        const w = savedTile.modelData;
                                        const src = rep.pageLink(w, rep.sourceLabel(w.source));
                                        if (savedTile.hiddenItem) {
                                            return (w.reason ? rep.escapeMarkup("“" + w.reason + "”") : "Hidden") + " · " + src;
                                        }
                                        const ths = w.themes || [];
                                        const theme = ths.length > 0 ? (rep.escapeMarkup(ths[0].name) + " · ") : "";
                                        const dims = (w.width > 0 && w.height > 0) ? (" · " + w.width + "x" + w.height) : "";
                                        const stars = Number(w.upvotes || 0) > 1 ? (" · ★" + w.upvotes) : "";
                                        return theme + src + dims + stars;
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }

        // ---- Chat with the curator ----
        ColumnLayout {
            id: chatCol
            anchors.fill: parent
            anchors.topMargin: body.tabTop
            anchors.leftMargin: Kirigami.Units.mediumSpacing
            anchors.rightMargin: Kirigami.Units.mediumSpacing
            anchors.bottomMargin: Kirigami.Units.mediumSpacing
            visible: rep.plasmoidRoot.activeTab === "chat"
            spacing: Kirigami.Units.mediumSpacing

            readonly property var llm: rep.plasmoidRoot.llmStatus || ({})
            readonly property string curatorName: {
                const model = llm.model ? String(llm.model) : "";
                const pretty = model.replace(/[-_]/g, " ").replace(/\b\w/g, c => c.toUpperCase());
                return pretty || String(llm.active_provider || "ollama");
            }
            // Only worth showing when the chosen provider isn't the one answering (no key yet).
            readonly property string missingKeyFor: {
                const prov = llm.active_provider ? String(llm.active_provider) : "";
                const cfg = llm.configured_provider ? String(llm.configured_provider) : "";
                return (prov && cfg && cfg !== prov && cfg !== "auto") ? (cfg.charAt(0).toUpperCase() + cfg.slice(1)) : "";
            }

            // Now showing, then the optional "Why?" note with Save / Never show, at the top so
            // feedback on the wallpaper comes before the conversation (Cole, 2026-12-04).
            RowLayout {
                Layout.fillWidth: true
                spacing: Kirigami.Units.mediumSpacing

                Rectangle {
                    id: chatThumbBox
                    Layout.preferredWidth: Kirigami.Units.gridUnit * 3
                    Layout.preferredHeight: Kirigami.Units.gridUnit * 2
                    radius: Kirigami.Units.cornerRadius
                    color: Qt.rgba(0.5, 0.5, 0.5, 0.14)
                    border.width: chatThumbMouse.containsMouse ? 2 : 0
                    border.color: Kirigami.Theme.highlightColor
                    clip: true

                    Image {
                        anchors.fill: parent
                        anchors.margins: chatThumbBox.border.width
                        source: (rep.currentWp && rep.currentWp.path) ? ("file://" + rep.currentWp.path) : ""
                        sourceSize: Qt.size(192, 128)
                        fillMode: Image.PreserveAspectCrop
                        asynchronous: true
                        cache: false
                        smooth: true
                    }

                    PlasmaComponents3.BusyIndicator {
                        anchors.centerIn: parent
                        width: Kirigami.Units.iconSizes.smallMedium
                        height: width
                        visible: rep.plasmoidRoot.busy
                        running: visible
                    }

                    MouseArea {
                        id: chatThumbMouse
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: rep.plasmoidRoot.activeTab = "controls"
                    }

                    PlasmaComponents3.ToolTip.visible: chatThumbMouse.containsMouse
                    PlasmaComponents3.ToolTip.text: "Open in Controls"
                }

                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: 0

                    PlasmaComponents3.Label {
                        Layout.fillWidth: true
                        text: (rep.currentWp && rep.currentWp.title) ? rep.prettyTitle(rep.currentWp.title) : "No wallpaper yet"
                        elide: Text.ElideRight
                    }
                    LinkLabel {
                        Layout.fillWidth: true
                        font: Kirigami.Theme.smallFont
                        opacity: 0.7
                        text: rep.escapeMarkup(rep.activeThemeObj ? rep.activeThemeObj.name : "Aura")
                              + (rep.currentWp && rep.currentWp.source
                                 ? (" · " + rep.pageLink(rep.currentWp, rep.sourceLabel(rep.currentWp.source))) : "")
                    }
                }

                PlasmaComponents3.ToolButton {
                    icon.name: "media-skip-forward-symbolic"
                    text: "Next wallpaper"
                    display: QQC2.AbstractButton.IconOnly
                    enabled: !rep.plasmoidRoot.busy
                    PlasmaComponents3.ToolTip.text: text
                    PlasmaComponents3.ToolTip.visible: hovered
                    onClicked: rep.plasmoidRoot.postApi("/api/next", {}, true)
                }
            }

            FeedbackRow {
                Layout.fillWidth: true
            }

            Kirigami.Separator {
                Layout.fillWidth: true
            }

            Kirigami.InlineMessage {
                Layout.fillWidth: true
                visible: chatCol.missingKeyFor !== ""
                type: Kirigami.MessageType.Warning
                text: "Using " + chatCol.curatorName + " until you add a " + chatCol.missingKeyFor + " key."
                actions: [
                    Kirigami.Action {
                        text: "Configure…"
                        icon.name: "configure"
                        onTriggered: Plasmoid.internalAction("configure").trigger()
                    }
                ]
            }

            Kirigami.InlineMessage {
                Layout.fillWidth: true
                visible: String(chatCol.llm.active_provider || "") === "none"
                type: Kirigami.MessageType.Information
                text: "Chat needs an AI model. Add an API key or a local model; photos and colours work without one."
                actions: [
                    Kirigami.Action {
                        text: "Configure…"
                        icon.name: "configure"
                        onTriggered: Plasmoid.internalAction("configure").trigger()
                    }
                ]
            }

            // On a music theme: what is playing, in one slim row, with a quick Save.
            RowLayout {
                Layout.fillWidth: true
                visible: rep.plasmoidRoot.musicReactive
                spacing: Kirigami.Units.smallSpacing

                Kirigami.Icon {
                    implicitWidth: Kirigami.Units.iconSizes.small
                    implicitHeight: Kirigami.Units.iconSizes.small
                    source: "music-note-16th"
                    isMask: true
                    color: Kirigami.Theme.textColor
                    opacity: rep.plasmoidRoot.musicLive ? 0.78 : 0.4
                }

                PlasmaComponents3.Label {
                    Layout.fillWidth: true
                    text: rep.musicSummary()
                    font: Kirigami.Theme.smallFont
                    opacity: 0.75
                    elide: Text.ElideRight
                }

                PlasmaComponents3.ToolButton {
                    visible: rep.plasmoidRoot.musicLive
                    icon.name: "document-save-symbolic"
                    text: "Save theme"
                    font: Kirigami.Theme.smallFont
                    PlasmaComponents3.ToolTip.text: "Name this look in Controls and keep it as a theme"
                    PlasmaComponents3.ToolTip.visible: hovered
                    onClicked: rep.saveMusicFromChat()
                }
            }

            ListView {
                id: chatList
                Layout.fillWidth: true
                Layout.fillHeight: true
                clip: true
                spacing: Kirigami.Units.mediumSpacing
                // Keep a short conversation next to the input box instead of under the tabs.
                topMargin: Math.max(0, height - contentHeight)
                model: rep.plasmoidRoot.chatMessages || []
                PlasmaComponents3.ScrollBar.vertical: PlasmaComponents3.ScrollBar {}

                onCountChanged: Qt.callLater(function() {
                    chatList.positionViewAtEnd();
                })

                PlasmaExtras.PlaceholderMessage {
                    anchors.centerIn: parent
                    width: parent.width - Kirigami.Units.gridUnit * 2
                    visible: chatList.count === 0
                    iconName: "dialog-messages"
                    text: "Steer your wallpapers"
                    explanation: rep.activeIsMusic
                                 ? "Aura follows what you play. Describe places or colors to lean toward, or ask it to shift faster or slower."
                                 : "Describe a mood, critique the current wallpaper, or ask for a few picks."
                }

                delegate: ColumnLayout {
                    id: msgDelegate
                    required property var modelData
                    required property int index
                    readonly property bool isUser: String(modelData.role || "") === "user"
                    readonly property var picks: modelData.picks || []
                    width: chatList.width - Kirigami.Units.largeSpacing
                    spacing: Kirigami.Units.smallSpacing

                    // Your messages: a tinted bubble on the right, with extra room above to start a new exchange.
                    Rectangle {
                        visible: msgDelegate.isUser
                        Layout.alignment: Qt.AlignRight
                        Layout.topMargin: msgDelegate.index > 0 ? Kirigami.Units.largeSpacing * 2 : 0
                        Layout.preferredWidth: Math.min(msgDelegate.width * 0.82, userText.implicitWidth + Kirigami.Units.largeSpacing * 2)
                        implicitHeight: userText.implicitHeight + Kirigami.Units.mediumSpacing * 2
                        radius: Kirigami.Units.cornerRadius
                        color: Qt.rgba(Kirigami.Theme.highlightColor.r, Kirigami.Theme.highlightColor.g, Kirigami.Theme.highlightColor.b, 0.16)

                        PlasmaComponents3.Label {
                            id: userText
                            anchors.fill: parent
                            anchors.leftMargin: Kirigami.Units.largeSpacing
                            anchors.rightMargin: Kirigami.Units.largeSpacing
                            anchors.topMargin: Kirigami.Units.mediumSpacing
                            anchors.bottomMargin: Kirigami.Units.mediumSpacing
                            wrapMode: Text.Wrap
                            text: String(msgDelegate.modelData.text || "")
                        }
                    }

                    // Aura's replies: plain text, no box, so the page isn't a stack of frames.
                    PlasmaComponents3.Label {
                        visible: !msgDelegate.isUser
                        Layout.fillWidth: true
                        Layout.rightMargin: msgDelegate.width * 0.12
                        wrapMode: Text.Wrap
                        text: String(msgDelegate.modelData.text || "")
                    }

                    // Picks: one row of small thumbnails; the title is in the tooltip.
                    RowLayout {
                        visible: msgDelegate.picks.length > 0
                        Layout.fillWidth: true
                        spacing: Kirigami.Units.smallSpacing

                        Repeater {
                            model: msgDelegate.picks.slice(0, 4)
                            delegate: Rectangle {
                                id: pickCard
                                required property var modelData
                                readonly property bool isActive: !!(rep.currentWp && Number(rep.currentWp.id) === Number(modelData.id))
                                // Same tile size whether there are 2, 3 or 4 picks.
                                Layout.preferredWidth: (msgDelegate.width - 3 * Kirigami.Units.smallSpacing) / 4
                                Layout.preferredHeight: Math.round(Layout.preferredWidth * 10 / 16)
                                radius: Kirigami.Units.cornerRadius
                                clip: true
                                color: Qt.rgba(0.5, 0.5, 0.5, 0.12)
                                border.width: (isActive || pickMouse.containsMouse) ? 2 : 0
                                border.color: Kirigami.Theme.highlightColor

                                Image {
                                    anchors.fill: parent
                                    anchors.margins: pickCard.border.width
                                    source: pickCard.modelData.local_path
                                            ? ("file://" + pickCard.modelData.local_path)
                                            : (pickCard.modelData.thumb_url || "")
                                    sourceSize: Qt.size(320, 200)
                                    fillMode: Image.PreserveAspectCrop
                                    asynchronous: true
                                    cache: false
                                    smooth: true
                                }

                                Kirigami.Icon {
                                    visible: pickCard.isActive
                                    anchors.right: parent.right
                                    anchors.bottom: parent.bottom
                                    anchors.margins: Kirigami.Units.smallSpacing
                                    width: Kirigami.Units.iconSizes.small
                                    height: width
                                    source: "checkmark-symbolic"
                                    color: "white"
                                    isMask: true
                                    Rectangle {
                                        z: -1
                                        anchors.centerIn: parent
                                        width: parent.width + 4
                                        height: width
                                        radius: width / 2
                                        color: Kirigami.Theme.highlightColor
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
                                PlasmaComponents3.ToolTip.text: (rep.prettyTitle(pickCard.modelData.title) || ("#" + pickCard.modelData.id))
                                                                + (pickCard.isActive ? "\nOn your desktop now" : "\nClick to use")
                            }
                        }

                        Item { Layout.fillWidth: true }
                    }
                }
            }

            // Starter suggestions only while the conversation is empty.
            Flow {
                Layout.fillWidth: true
                visible: chatList.count === 0
                spacing: Kirigami.Units.smallSpacing

                Repeater {
                    model: rep.activeIsMusic
                           ? ["Rainy Japanese cities", "Warmer accents", "Shift faster with music", "Save this vibe"]
                           : ["Show 4 fresh picks", "Darker & moodier", "Less cluttered", "Broaden variety"]
                    delegate: PlasmaComponents3.Button {
                        required property string modelData
                        readonly property bool isSave: modelData === "Save this vibe"
                        text: modelData
                        icon.name: isSave ? "document-save-symbolic" : ""
                        // Saving needs something playing; the rest are ordinary chat requests.
                        enabled: isSave ? rep.plasmoidRoot.musicLive : !rep.plasmoidRoot.chatBusy
                        onClicked: {
                            if (isSave) {
                                rep.saveMusicFromChat();
                            } else {
                                rep.plasmoidRoot.sendChat(modelData === "Broaden variety"
                                                          ? "Reset narrow filters and broaden variety for this theme"
                                                          : modelData);
                            }
                        }
                    }
                }
            }

            PlasmaComponents3.Label {
                Layout.fillWidth: true
                visible: rep.plasmoidRoot.statusNotice !== ""
                text: rep.plasmoidRoot.statusNotice
                font: Kirigami.Theme.smallFont
                color: Kirigami.Theme.neutralTextColor
                wrapMode: Text.Wrap
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: Kirigami.Units.smallSpacing

                PlasmaComponents3.TextField {
                    id: chatInput
                    Layout.fillWidth: true
                    placeholderText: rep.plasmoidRoot.chatBusy ? "Thinking…" : "Describe a mood or critique this one…"
                    enabled: !rep.plasmoidRoot.chatBusy
                    Keys.onReturnPressed: sendBtn.clicked()
                    Keys.onEnterPressed: sendBtn.clicked()
                }

                PlasmaComponents3.BusyIndicator {
                    visible: rep.plasmoidRoot.chatBusy
                    running: visible
                    Layout.preferredWidth: Kirigami.Units.iconSizes.medium
                    Layout.preferredHeight: Kirigami.Units.iconSizes.medium
                }

                PlasmaComponents3.ToolButton {
                    id: sendBtn
                    visible: !rep.plasmoidRoot.chatBusy
                    icon.name: "document-send-symbolic"
                    text: "Send"
                    display: QQC2.AbstractButton.IconOnly
                    enabled: chatInput.text.trim().length > 0
                    PlasmaComponents3.ToolTip.text: text
                    PlasmaComponents3.ToolTip.visible: hovered
                    onClicked: {
                        const t = chatInput.text.trim();
                        if (t.length > 0 && !rep.plasmoidRoot.chatBusy) {
                            chatInput.text = "";
                            rep.plasmoidRoot.sendChat(t);
                        }
                    }
                }

                PlasmaComponents3.ToolButton {
                    id: chatMenuBtn
                    icon.name: "overflow-menu"
                    text: "More"
                    display: QQC2.AbstractButton.IconOnly
                    PlasmaComponents3.ToolTip.text: "Curator: " + chatCol.curatorName
                    PlasmaComponents3.ToolTip.visible: hovered && !chatMenu.visible
                    onClicked: chatMenu.open()

                    PlasmaComponents3.Menu {
                        id: chatMenu
                        y: -height
                        PlasmaComponents3.MenuItem {
                            text: "Broaden variety"
                            icon.name: "zoom-out-symbolic"
                            enabled: !rep.plasmoidRoot.chatBusy
                            onClicked: rep.plasmoidRoot.sendChat("Reset narrow filters and broaden variety for this theme")
                        }
                        PlasmaComponents3.MenuItem {
                            text: "Clear conversation"
                            icon.name: "edit-clear-history"
                            enabled: !rep.plasmoidRoot.chatBusy && chatList.count > 0
                            onClicked: rep.plasmoidRoot.clearChat()
                        }
                        PlasmaComponents3.MenuSeparator {}
                        PlasmaComponents3.MenuItem {
                            text: "Curator: " + chatCol.curatorName
                            enabled: false
                        }
                    }
                }
            }
        }

    }

    // A slim 0…1 bar for the music card (Energy / Valence / Warmth); the exact value is on hover.
    // One line of StyledText whose links open in the default browser.
    component LinkLabel: PlasmaComponents3.Label {
        id: linkLabel
        property int idleCursor: Qt.ArrowCursor
        textFormat: Text.StyledText
        elide: Text.ElideRight
        maximumLineCount: 1
        onLinkActivated: link => Qt.openUrlExternally(link)

        HoverHandler {
            cursorShape: linkLabel.hoveredLink ? Qt.PointingHandCursor : linkLabel.idleCursor
        }
        PlasmaComponents3.ToolTip.visible: hoveredLink !== ""
        PlasmaComponents3.ToolTip.text: hoveredLink.startsWith("file://") ? "Open file" : "Open photo page in browser"
    }

    component MoodBar: RowLayout {
        id: moodBar
        required property string label
        required property real value
        spacing: Kirigami.Units.smallSpacing

        PlasmaComponents3.Label {
            text: moodBar.label
            font: Kirigami.Theme.smallFont
            opacity: 0.6
        }

        Rectangle {
            implicitWidth: Kirigami.Units.gridUnit * 2
            implicitHeight: 4
            Layout.alignment: Qt.AlignVCenter
            radius: 2
            color: Qt.rgba(Kirigami.Theme.textColor.r, Kirigami.Theme.textColor.g, Kirigami.Theme.textColor.b, 0.15)

            Rectangle {
                width: parent.width * moodBar.value
                height: parent.height
                radius: 2
                color: Kirigami.Theme.highlightColor
                Behavior on width {
                    NumberAnimation { duration: Kirigami.Units.longDuration }
                }
            }
        }

        HoverHandler { id: moodHover }
        PlasmaComponents3.ToolTip.visible: moodHover.hovered
        PlasmaComponents3.ToolTip.text: moodBar.label + ": " + Math.round(moodBar.value * 100) + "%"
    }

    // Optional "Why?" note, then Save / Never show. The note goes with whichever button is pressed;
    // Enter does nothing on purpose (it used to record a Like even when the note was a complaint).
    component FeedbackRow: RowLayout {
        spacing: Kirigami.Units.smallSpacing

        PlasmaComponents3.TextField {
            id: noteField
            Layout.fillWidth: true
            placeholderText: rep.plasmoidRoot.noteConfirmation !== "" ? rep.plasmoidRoot.noteConfirmation : "Why? (optional)"
            enabled: !!rep.currentWp && !rep.plasmoidRoot.busy
            PlasmaComponents3.ToolTip.text: "An optional note sent with Save or Never show. Aura learns it for this theme, "
                                            + "for every theme, or both, depending on what it says."
            PlasmaComponents3.ToolTip.visible: hovered && text === ""
            PlasmaComponents3.ToolTip.delay: Kirigami.Units.toolTipDelay
        }

        PlasmaComponents3.Button {
            readonly property int ups: rep.currentWp ? Number(rep.currentWp.upvotes || 0) : 0
            icon.name: ups > 0 ? "starred-symbolic" : "non-starred-symbolic"
            text: ups > 0 ? "Saved" : "Save"
            enabled: !!rep.currentWp && !rep.plasmoidRoot.busy
            onClicked: {
                rep.plasmoidRoot.postApi("/api/vote", {vote: 1, reason: noteField.text.trim()}, false);
                noteField.text = "";
            }
        }

        PlasmaComponents3.Button {
            icon.name: "view-hidden-symbolic"
            text: "Never show"
            enabled: !!rep.currentWp && !rep.plasmoidRoot.busy
            PlasmaComponents3.ToolTip.text: "Ban this image everywhere and skip to the next one. You can undo for 10 seconds."
            PlasmaComponents3.ToolTip.visible: hovered
            PlasmaComponents3.ToolTip.delay: Kirigami.Units.toolTipDelay
            onClicked: {
                rep.plasmoidRoot.banCurrent(noteField.text.trim());
                noteField.text = "";
            }
        }
    }
}

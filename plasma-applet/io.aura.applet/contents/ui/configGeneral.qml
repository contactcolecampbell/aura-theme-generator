/*
    Aura settings as a standard Plasma "Configure…" page (right-click → Configure Aura Wallpaper…).
    Settings live in aurad, so the page reads /api/config on open and posts it back on Apply / OK.
    Plasma's dialog enables Apply (and asks before closing) while `unsavedChanges` is true.
    SPDX-License-Identifier: GPL-2.0-or-later
*/
import QtCore
import QtQuick
import QtQuick.Controls as QQC2
import QtQuick.Dialogs as Dialogs
import QtQuick.Layouts
import org.kde.kirigami as Kirigami
import org.kde.kcmutils as KCM

KCM.SimpleKCM {
    id: page

    property string apiBase: "http://127.0.0.1:49731"
    // The settings as last loaded from or saved to aurad (JSON); "" until the first load.
    property string savedState: ""
    readonly property bool unsavedChanges: savedState !== "" && JSON.stringify(currentSettings()) !== savedState
    property string saveError: ""
    readonly property var providerIds: ["gemini", "anthropic", "openai", "ollama", "auto"]
    readonly property var imaginationIds: ["never", "sometimes", "often"]
    readonly property var driftModeIds: ["off", "fast", "continuous"]
    readonly property var braveSeedIds: ["surface", "accent"]
    readonly property var musicPaceIds: ["calm", "smooth", "reactive"]
    readonly property var overnightModeIds: ["off", "auto", "fixed"]
    property string ignoreError: ""
    property var auraStateMeta: ({}) // /api/state extras (e.g. brave_policy); not part of currentSettings()
    property var imageStatus: ({}) // local generator status from aurad
    property string localModelKey: "z-image-turbo"
    // "1:00 AM" or "01:00", as the locale writes the hours of the day.
    readonly property var hourNames: {
        const names = [];
        for (let h = 0; h < 24; h++) {
            names.push(Qt.formatTime(new Date(2000, 0, 1, h, 0), Qt.locale().timeFormat(Locale.ShortFormat)));
        }
        return names;
    }
    readonly property var localModels: {
        const list = page.imageStatus.local_models || [];
        if (list.length === 0) {
            return [{ key: "z-image-turbo", text: "Z-Image Turbo" }];
        }
        const kind = { light: " (lighter)", heavy: " (heavier)", auto: " (learns from your votes)" };
        return list.map(m => ({
            key: m.key,
            text: m.label + (kind[m.weight] || "") + (m.installed ? "" : ", not installed")
        }));
    }

    // An editable SpinBox only updates `value` when editing ends: read what is typed right now.
    function typedValue(spin) {
        const input = spin.contentItem;
        if (input && input.activeFocus && input.text !== undefined) {
            const v = spin.valueFromText(input.text, spin.locale);
            if (!isNaN(v)) {
                return Math.max(spin.from, Math.min(spin.to, v));
            }
        }
        return spin.value;
    }

    function currentSettings() {
        const dirs = localDirsField.text.split(",").map(s => s.trim()).filter(s => s.length > 0);
        const driftMode = driftModeIds[driftModeCombo.currentIndex] || "fast";
        return {
            interval_minutes: typedValue(intervalSpin),
            fade_duration_ms: typedValue(fadeSpin),
            local_wallpaper_dirs: dirs.length > 0 ? dirs : ["~/Pictures/Wallpapers"],
            theme_drift_mode: driftMode,
            smooth_theme_transition: driftMode !== "off",
            sync_gtk4_accent: gtk4Check.checked,
            sync_konsole: konsoleCheck.checked,
            sync_alacritty: alacrittyCheck.checked,
            sync_brave: braveCheck.checked,
            brave_theme_seed: braveSeedIds[braveSeedCombo.currentIndex] || "surface",
            sync_t3: t3Check.checked,
            sync_obsidian: obsidianCheck.checked,
            llm_provider: providerIds[providerCombo.currentIndex] || "gemini",
            ollama_enabled: ollamaCheck.checked,
            vision_vetting_enabled: visionCheck.checked,
            ai_wallpapers_enabled: aiWallpapersCheck.checked,
            ai_wallpaper_ratio: Math.round(aiRatioSlider.value) / 100,
            ai_imagination: imaginationIds[imaginationCombo.currentIndex] || "sometimes",
            local_ai_enabled: localAiCheck.checked,
            local_ai_model: page.localModelKey,
            overnight_ai_mode: overnightModeIds[overnightModeCombo.currentIndex] || "auto",
            overnight_ai_count: typedValue(overnightSpin),
            overnight_start_hour: overnightStartCombo.currentIndex,
            overnight_end_hour: overnightEndCombo.currentIndex,
            music_enabled: musicEnabledCheck.checked,
            music_sources_apps: musicAppsCheck.checked,
            music_sources_web_music: musicWebCheck.checked,
            music_sources_youtube: musicYoutubeCheck.checked,
            music_pipewire_dsp: musicDspCheck.checked,
            music_shift_sensitivity: musicPaceIds[musicPaceCombo.currentIndex] || "smooth",
            music_override_solar: musicOverrideSolarCheck.checked
        };
    }

    function addFolder(url) {
        const home = String(StandardPaths.writableLocation(StandardPaths.HomeLocation)).replace(/^file:\/\//, "");
        let path = decodeURIComponent(String(url).replace(/^file:\/\//, ""));
        if (home && (path === home || path.startsWith(home + "/"))) {
            path = "~" + path.slice(home.length);
        }
        const dirs = localDirsField.text.split(",").map(s => s.trim()).filter(s => s.length > 0);
        if (dirs.indexOf(path) < 0) {
            dirs.push(path);
        }
        localDirsField.text = dirs.join(", ");
    }

    function applyConfig(cfg) {
        if (cfg.interval_minutes !== undefined) {
            intervalSpin.value = Number(cfg.interval_minutes);
        }
        if (cfg.fade_duration_ms !== undefined) {
            fadeSpin.value = Number(cfg.fade_duration_ms);
        }
        localDirsField.text = (cfg.local_wallpaper_dirs || []).join(", ");
        const mode = String(cfg.theme_drift_mode || (cfg.smooth_theme_transition === false ? "off" : "fast")).toLowerCase();
        driftModeCombo.currentIndex = Math.max(0, driftModeIds.indexOf(mode));
        gtk4Check.checked = cfg.sync_gtk4_accent !== false;
        konsoleCheck.checked = !!cfg.sync_konsole;
        alacrittyCheck.checked = !!cfg.sync_alacritty;
        braveCheck.checked = !!cfg.sync_brave;
        braveSeedCombo.currentIndex = Math.max(0, braveSeedIds.indexOf(String(cfg.brave_theme_seed || "surface").toLowerCase()));
        t3Check.checked = !!cfg.sync_t3;
        obsidianCheck.checked = !!cfg.sync_obsidian;
        const idx = providerIds.indexOf(String(cfg.llm_provider || "gemini").toLowerCase());
        providerCombo.currentIndex = Math.max(0, idx);
        ollamaCheck.checked = cfg.ollama_enabled !== false;
        visionCheck.checked = cfg.vision_vetting_enabled !== false;
        aiWallpapersCheck.checked = !!cfg.ai_wallpapers_enabled;
        if (cfg.ai_wallpaper_ratio !== undefined) {
            aiRatioSlider.value = Math.round(Number(cfg.ai_wallpaper_ratio) * 100);
        }
        localAiCheck.checked = cfg.local_ai_enabled !== false;
        page.localModelKey = String(cfg.local_ai_model || "z-image-turbo");
        imaginationCombo.currentIndex = Math.max(0, imaginationIds.indexOf(String(cfg.ai_imagination || "sometimes")));
        const rawNightMode = String(cfg.overnight_ai_mode || "").toLowerCase();
        const nightMode = overnightModeIds.indexOf(rawNightMode) >= 0
            ? rawNightMode
            : (Number(cfg.overnight_ai_count || 0) <= 0 ? "off" : "fixed");
        overnightModeCombo.currentIndex = Math.max(0, overnightModeIds.indexOf(nightMode));
        overnightSpin.value = Math.max(1, Number(cfg.overnight_ai_count) || 4);
        if (cfg.overnight_start_hour !== undefined) {
            overnightStartCombo.currentIndex = Number(cfg.overnight_start_hour) % 24;
        }
        if (cfg.overnight_end_hour !== undefined) {
            overnightEndCombo.currentIndex = Number(cfg.overnight_end_hour) % 24;
        }
        musicEnabledCheck.checked = cfg.music_enabled !== false;
        musicAppsCheck.checked = cfg.music_sources_apps !== false;
        musicWebCheck.checked = cfg.music_sources_web_music !== false;
        musicYoutubeCheck.checked = cfg.music_sources_youtube !== false;
        musicDspCheck.checked = cfg.music_pipewire_dsp !== false;
        musicPaceCombo.currentIndex = Math.max(0, musicPaceIds.indexOf(String(cfg.music_shift_sensitivity || "smooth").toLowerCase()));
        musicOverrideSolarCheck.checked = !!cfg.music_override_solar;
    }

    function fetchMeta() {
        const meta = new XMLHttpRequest();
        meta.open("GET", apiBase + "/api/state");
        meta.onreadystatechange = function() {
            if (meta.readyState !== XMLHttpRequest.DONE || meta.status !== 200) {
                return;
            }
            try {
                page.auraStateMeta = JSON.parse(meta.responseText) || {};
            } catch (e) {
                page.auraStateMeta = {};
            }
        };
        meta.send();
    }

    // Stop ignoring a source added with "Not music" in the popup; this applies at once (no Apply).
    function unignore(id) {
        page.ignoreError = "";
        const xhr = new XMLHttpRequest();
        xhr.open("POST", apiBase + "/api/music/unignore");
        xhr.setRequestHeader("Content-Type", "application/json");
        xhr.onreadystatechange = function() {
            if (xhr.readyState !== XMLHttpRequest.DONE) {
                return;
            }
            try {
                let res = {};
                try {
                    res = JSON.parse(xhr.responseText || "{}") || {};
                } catch (e) {
                    res = {};
                }
                if (xhr.status !== 200 || res.ok === false) {
                    page.ignoreError = res.error || (xhr.status === 0 ? "Aura's service (aurad) is not running."
                                                                       : "HTTP " + xhr.status);
                }
                page.fetchMeta();
            } catch (e) {
                // the dialog was closed before aurad answered
            }
        };
        xhr.send(JSON.stringify({id: id}));
    }

    function refreshImageStatus() {
        const status = new XMLHttpRequest();
        status.open("GET", apiBase + "/api/providers");
        status.onreadystatechange = function() {
            if (status.readyState !== XMLHttpRequest.DONE || status.status !== 200) {
                return;
            }
            try {
                page.imageStatus = (JSON.parse(status.responseText) || {}).image || {};
            } catch (e) {
                // ignore malformed response
            }
        };
        status.send();
    }

    function load() {
        const xhr = new XMLHttpRequest();
        xhr.open("GET", apiBase + "/api/config");
        xhr.onreadystatechange = function() {
            if (xhr.readyState !== XMLHttpRequest.DONE || xhr.status !== 200) {
                return;
            }
            page.applyConfig(JSON.parse(xhr.responseText) || {});
            page.savedState = JSON.stringify(page.currentSettings());
        };
        xhr.send();

        refreshImageStatus();

        fetchMeta();
    }

    // Plasma's configure dialog calls this on Apply / OK. The page counts as saved at once; if aurad
    // refuses or is not running, the changes count as unsaved again (Apply re-enables) with the error.
    function saveConfig() {
        const settings = currentSettings();
        intervalSpin.value = settings.interval_minutes; // commit numbers still being typed
        fadeSpin.value = settings.fade_duration_ms;
        overnightSpin.value = settings.overnight_ai_count;
        const previous = page.savedState;
        page.savedState = JSON.stringify(settings);
        page.saveError = "";
        const xhr = new XMLHttpRequest();
        xhr.open("POST", apiBase + "/api/config");
        xhr.setRequestHeader("Content-Type", "application/json");
        xhr.onreadystatechange = function() {
            if (xhr.readyState !== XMLHttpRequest.DONE) {
                return;
            }
            try {
                let res = {};
                try {
                    res = JSON.parse(xhr.responseText || "{}") || {};
                } catch (e) {
                    res = {};
                }
                if (xhr.status !== 200 || !res.ok) {
                    page.savedState = previous;
                    page.saveError = res.error || (xhr.status === 0 ? "Aura's service (aurad) is not running."
                                                                    : "HTTP " + xhr.status);
                    return;
                }
                if (res.config) { // show what aurad kept (it clamps out-of-range values)
                    page.applyConfig(res.config);
                    page.savedState = JSON.stringify(page.currentSettings());
                }
                page.refreshImageStatus();
            } catch (e) {
                // the dialog was closed (OK) before aurad answered
            }
        };
        xhr.send(JSON.stringify(settings));
    }

    Component.onCompleted: load()

    Kirigami.FormLayout {
        Kirigami.InlineMessage {
            Kirigami.FormData.isSection: true
            Layout.fillWidth: true
            visible: page.saveError !== ""
            type: Kirigami.MessageType.Error
            text: "Could not save: " + page.saveError
        }

        Kirigami.Separator {
            Kirigami.FormData.isSection: true
            Kirigami.FormData.label: "Rotation"
        }

        QQC2.SpinBox {
            id: intervalSpin
            Kirigami.FormData.label: "Change wallpaper every:"
            from: 1
            to: 1440
            value: 15
            editable: true
            textFromValue: (value, locale) => value + " min"
            valueFromText: (text, locale) => parseInt(String(text).replace(/[^0-9]/g, ""), 10) || 15
        }

        QQC2.SpinBox {
            id: fadeSpin
            Kirigami.FormData.label: "Crossfade:"
            from: 200
            to: 8000
            stepSize: 200
            value: 1800
            editable: true
            textFromValue: (value, locale) => (value / 1000).toLocaleString(locale, "f", 1) + " s"
            valueFromText: (text, locale) => Math.round((parseFloat(String(text).replace(",", ".")) || 1.8) * 1000)
        }

        RowLayout {
            Kirigami.FormData.label: "Local folders:"
            QQC2.TextField {
                id: localDirsField
                Layout.minimumWidth: Kirigami.Units.gridUnit * 14
                placeholderText: "~/Pictures/Wallpapers"
            }
            QQC2.Button {
                icon.name: "document-open-folder"
                text: "Add…"
                onClicked: folderDialog.open()
            }
            Dialogs.FolderDialog {
                id: folderDialog
                title: "Add a Wallpaper Folder"
                currentFolder: StandardPaths.writableLocation(StandardPaths.PicturesLocation)
                onAccepted: page.addFolder(selectedFolder)
            }
        }

        Kirigami.Separator {
            Kirigami.FormData.isSection: true
            Kirigami.FormData.label: "Desktop colors"
        }

        QQC2.ComboBox {
            id: driftModeCombo
            Kirigami.FormData.label: "Transitions:"
            model: ["Snap immediately", "Gentle drift (20s)", "Continuous gradient (15m)"]
            currentIndex: 1
        }

        QQC2.Label {
            Layout.maximumWidth: Kirigami.Units.gridUnit * 22
            wrapMode: Text.WordWrap
            font: Kirigami.Theme.smallFont
            opacity: 0.75
            text: "Continuous mode drifts toward the next wallpaper across the interval, in fewer steps "
                  + "on battery. Colours that need to catch up after an automatic switch ease in over "
                  + "5 minutes; Next and light/dark switches stay quick."
        }

        QQC2.CheckBox {
            id: gtk4Check
            Kirigami.FormData.label: "Also recolor:"
            text: "GTK 4 apps"
        }

        QQC2.CheckBox {
            id: konsoleCheck
            text: "Konsole"
        }

        QQC2.CheckBox {
            id: alacrittyCheck
            text: "Alacritty"
        }

        QQC2.CheckBox {
            id: t3Check
            text: "T3 Code"
        }

        QQC2.CheckBox {
            id: obsidianCheck
            text: "Obsidian"
        }

        QQC2.CheckBox {
            id: braveCheck
            text: "Brave Browser (managed policy)"
        }

        QQC2.ComboBox {
            id: braveSeedCombo
            Kirigami.FormData.label: "Brave color:"
            enabled: braveCheck.checked
            model: ["Subtle surface (calm)", "Wallpaper accent"]
        }

        QQC2.Label {
            visible: braveCheck.checked
            Layout.maximumWidth: Kirigami.Units.gridUnit * 22
            wrapMode: Text.WordWrap
            font: Kirigami.Theme.smallFont
            opacity: 0.75
            text: {
                const policy = page.auraStateMeta.brave_policy || {};
                if (policy.writable === false) {
                    return "/etc/brave/policies/managed/aura-theme.json is not writable, so Brave cannot be recolored "
                           + "until that file or folder is made writable for Aura.";
                }
                return "To compare with Brave's built-in theme, turn this off and choose QT or GTK in "
                       + "Brave's Appearance settings.";
            }
        }

        Kirigami.Separator {
            Kirigami.FormData.isSection: true
            Kirigami.FormData.label: "Music"
        }

        QQC2.CheckBox {
            id: musicEnabledCheck
            Kirigami.FormData.label: "Live music:"
            text: "Enable live music theming"
            checked: true
        }

        QQC2.CheckBox {
            id: musicAppsCheck
            Kirigami.FormData.label: "Listen to:"
            enabled: musicEnabledCheck.checked
            text: "Dedicated music apps (Spotify, local players)"
            checked: true
        }

        QQC2.CheckBox {
            id: musicWebCheck
            enabled: musicEnabledCheck.checked
            text: "Music websites (YouTube Music, Bandcamp, SoundCloud)"
            checked: true
        }

        QQC2.CheckBox {
            id: musicYoutubeCheck
            enabled: musicEnabledCheck.checked
            text: "YouTube & browser video (strict music gate)"
            checked: true
        }

        QQC2.CheckBox {
            id: musicDspCheck
            enabled: musicEnabledCheck.checked
            text: "Local PipeWire audio analysis (live sets & speech filter)"
            checked: true
        }

        QQC2.ComboBox {
            id: musicPaceCombo
            Kirigami.FormData.label: "Mood shift pace:"
            enabled: musicEnabledCheck.checked
            implicitWidth: Kirigami.Units.gridUnit * 8 // fixed: avoids an implicitWidth binding loop
            model: ["Calm", "Smooth", "Reactive"]
            currentIndex: 1
        }

        QQC2.CheckBox {
            id: musicOverrideSolarCheck
            enabled: musicEnabledCheck.checked
            text: "Let music override Light/Dark"
        }

        QQC2.Label {
            visible: musicEnabledCheck.checked
            Layout.maximumWidth: Kirigami.Units.gridUnit * 22
            wrapMode: Text.WordWrap
            font: Kirigami.Theme.smallFont
            opacity: 0.75
            text: "Only the Live Music theme, and saved themes set to react to music, follow what you play. "
                  + "Audio sampling stays local; track titles and artists may be sent to your configured AI model when enabled."
                  + (page.auraStateMeta.music && page.auraStateMeta.music.plasma_browser_integration_detected === false
                     && (musicWebCheck.checked || musicYoutubeCheck.checked)
                     ? " Browser music needs the Plasma Browser Integration extension." : "")
        }

        ColumnLayout {
            Kirigami.FormData.label: "Ignored sources:"
            Kirigami.FormData.labelAlignment: Qt.AlignTop
            Layout.maximumWidth: Kirigami.Units.gridUnit * 22
            spacing: 0

            readonly property var ignored: (page.auraStateMeta.music && page.auraStateMeta.music.ignored_sources) || []

            QQC2.Label {
                visible: parent.ignored.length === 0
                wrapMode: Text.WordWrap
                Layout.fillWidth: true
                opacity: 0.6
                text: "None. Press Not music in the popup to stop following a source."
            }

            Repeater {
                model: parent.ignored
                delegate: RowLayout {
                    required property var modelData
                    Layout.fillWidth: true
                    spacing: Kirigami.Units.smallSpacing

                    QQC2.Label {
                        Layout.fillWidth: true
                        text: String(modelData.label || modelData.match_value || "")
                        elide: Text.ElideRight
                    }
                    QQC2.Label {
                        text: String(modelData.match_kind || "").replace(/_/g, " ")
                        font: Kirigami.Theme.smallFont
                        opacity: 0.6
                    }
                    QQC2.ToolButton {
                        icon.name: "edit-delete-remove"
                        text: "Remove"
                        display: QQC2.AbstractButton.IconOnly
                        QQC2.ToolTip.text: "Follow " + String(modelData.label || "this source") + " again"
                        QQC2.ToolTip.visible: hovered
                        onClicked: page.unignore(modelData.id)
                    }
                }
            }

            QQC2.Label {
                visible: page.ignoreError !== ""
                Layout.fillWidth: true
                wrapMode: Text.WordWrap
                color: Kirigami.Theme.negativeTextColor
                text: "Could not remove: " + page.ignoreError
            }
        }

        Kirigami.Separator {
            Kirigami.FormData.isSection: true
            Kirigami.FormData.label: "AI curator"
        }

        QQC2.ComboBox {
            id: providerCombo
            Kirigami.FormData.label: "Provider:"
            model: ["Gemini", "Anthropic", "OpenAI / OpenRouter", "Ollama (local)", "Automatic"]
        }

        QQC2.CheckBox {
            id: ollamaCheck
            text: "Fall back to local Ollama"
        }

        QQC2.CheckBox {
            id: visionCheck
            text: "Check new wallpapers with vision before showing them"
        }

        QQC2.CheckBox {
            id: aiWallpapersCheck
            text: "Mix in AI-generated wallpapers"
        }

        RowLayout {
            Kirigami.FormData.label: "At most:"
            enabled: aiWallpapersCheck.checked
            spacing: Kirigami.Units.smallSpacing

            QQC2.Slider {
                id: aiRatioSlider
                Layout.preferredWidth: Kirigami.Units.gridUnit * 12
                from: 0
                to: 100
                stepSize: 5
                snapMode: QQC2.Slider.SnapAlways
                value: 35
            }

            QQC2.Label {
                Layout.minimumWidth: Kirigami.Units.gridUnit * 6
                text: Math.round(aiRatioSlider.value) + "% AI-generated"
            }
        }

        QQC2.Label {
            visible: aiWallpapersCheck.checked
            Layout.maximumWidth: Kirigami.Units.gridUnit * 22
            wrapMode: Text.WordWrap
            font: Kirigami.Theme.smallFont
            opacity: 0.75
            text: "Of the last 20 wallpapers shown, no more than this share are AI-generated; the rest are photos. "
                  + "0% shows no AI wallpapers, 100% removes the limit. An AI wallpaper you ask for in chat is still shown. "
                  + "The overnight batch draws no more than this share either."
        }

        QQC2.ComboBox {
            id: imaginationCombo
            Kirigami.FormData.label: "Imaginative touches:"
            enabled: aiWallpapersCheck.checked
            model: ["Never", "Sometimes", "Often"]
            currentIndex: 1
        }

        QQC2.Label {
            visible: aiWallpapersCheck.checked
            Layout.maximumWidth: Kirigami.Units.gridUnit * 22
            wrapMode: Text.WordWrap
            font: Kirigami.Theme.smallFont
            opacity: 0.75
            text: "One believable made-up detail in an AI wallpaper, like sky lanterns or a stone giant in the snow. "
                  + "Never creatures, planets or impossible physics."
        }

        QQC2.CheckBox {
            id: localAiCheck
            enabled: aiWallpapersCheck.checked
            text: "If cloud services fail, generate on this computer"
        }

        QQC2.ComboBox {
            id: localModelCombo
            Kirigami.FormData.label: "Local model:"
            enabled: aiWallpapersCheck.checked && localAiCheck.checked
            model: page.localModels
            textRole: "text"
            valueRole: "key"
            implicitContentWidthPolicy: QQC2.ComboBox.WidestText
            currentIndex: Math.max(0, page.localModels.findIndex(m => m.key === page.localModelKey))
            onActivated: index => page.localModelKey = page.localModels[index].key
        }

        QQC2.Label {
            visible: aiWallpapersCheck.checked
            Layout.maximumWidth: Kirigami.Units.gridUnit * 22
            wrapMode: Text.WordWrap
            font: Kirigami.Theme.smallFont
            opacity: 0.75
            text: {
                const s = page.imageStatus;
                const chosen = (s.local_models || []).find(m => m.key === page.localModelKey) || {};
                const auto = chosen.key === "auto";
                // The command that fetches the drawing program and models, from the service.
                const install = s.local_install_command || "aura-theme-generator local-ai install";
                if (!s.local_installed && !(s.local_models || []).some(m => m.installed)) {
                    // local_backend is only set once the drawing program itself is there.
                    return (s.local_backend
                            ? "The drawing program is installed, but no model is downloaded yet."
                            : "Nothing is installed for drawing on this computer yet.")
                           + " In a terminal, run: " + install
                           + " (for AMD, Intel and NVIDIA graphics cards).";
                }
                if (auto && !chosen.installed) {
                    return "Neither heavier model is downloaded yet (" + install
                           + " --model krea2-turbo --model ernie-image-turbo), so Z-Image Turbo is used.";
                }
                if (chosen.key && !chosen.installed) {
                    return chosen.label + " is not downloaded yet (" + install + " --model "
                           + chosen.key + "), so Z-Image Turbo is used.";
                }
                if (!s.local_installed) {
                    return "No local model is installed (" + install + ").";
                }
                const power = s.on_ac_power ? "plugged in now" : "on battery now, so it waits";
                const ram = chosen.ram_gb
                    ? (auto ? ", up to " : ", about ") + Math.round(chosen.ram_gb) + " GB of RAM free" : "";
                let learned = "";
                if (auto) {
                    const votes = s.model_votes || {};
                    const heavy = (s.local_models || []).filter(m => m.weight === "heavy" && m.installed);
                    const made = heavy.filter(m => (votes[m.key] || {}).made > 0).map(m => {
                        const v = votes[m.key];
                        return m.short + " drew " + v.made + " (" + v.liked + " saved, " + v.disliked + " hidden)";
                    });
                    learned = "Takes turns, then favours the one whose pictures you save for each kind of scene. "
                              + (made.length ? "So far " + made.join(", ") + ". " : "");
                }
                return learned + "Runs only while plugged in (" + power + ") with the CPU and GPU mostly idle"
                       + ram + ". Tried after Gemini, OpenAI and Cloudflare.";
            }
        }

        Kirigami.Separator {
            Kirigami.FormData.isSection: true
            Kirigami.FormData.label: "Overnight"
        }

        QQC2.ComboBox {
            id: overnightModeCombo
            Kirigami.FormData.label: "Full-size AI wallpapers:"
            enabled: aiWallpapersCheck.checked && localAiCheck.checked
            implicitWidth: Kirigami.Units.gridUnit * 14 // fixed: avoids an implicitWidth binding loop
            model: ["Off", "Automatic (from daily use)", "Fixed number"]
            currentIndex: 1
        }

        QQC2.SpinBox {
            id: overnightSpin
            Kirigami.FormData.label: "Per night:"
            visible: overnightModeCombo.currentIndex === 2
            enabled: overnightModeCombo.enabled && overnightModeCombo.currentIndex === 2
            from: 1
            to: 24
            value: 4
            editable: true
            textFromValue: (value, locale) => value + " a night"
            valueFromText: (text, locale) => Math.max(1, parseInt(String(text).replace(/[^0-9]/g, ""), 10) || 4)
        }

        RowLayout {
            Kirigami.FormData.label: "Between:"
            enabled: overnightModeCombo.enabled && overnightModeCombo.currentIndex > 0
            QQC2.ComboBox {
                id: overnightStartCombo
                model: page.hourNames
                currentIndex: 1
            }
            QQC2.Label {
                text: "and"
            }
            QQC2.ComboBox {
                id: overnightEndCombo
                model: page.hourNames
                currentIndex: 6
            }
        }

        QQC2.Label {
            visible: overnightModeCombo.enabled
            Layout.maximumWidth: Kirigami.Units.gridUnit * 22
            wrapMode: Text.WordWrap
            font: Kirigami.Theme.smallFont
            opacity: 0.75
            text: {
                if (overnightModeCombo.currentIndex === 0) {
                    return "Off. When on, the local model draws wallpapers at your screen's full size "
                           + "while nobody uses the computer.";
                }
                const s = page.imageStatus.overnight || {};
                const sizes = s.sizes || {};
                const size = key => sizes[key] ? sizes[key][0] + " × " + sizes[key][1] : "";
                const models = (page.imageStatus.local_models || []).filter(m => m.weight !== "auto" && m.installed
                    && (page.localModelKey === "auto" ? m.weight === "heavy" : m.key === page.localModelKey));
                const screen = s.screen ? s.screen[0] + " × " + s.screen[1] : "";
                const drawn = models.filter(m => size(m.key)).map(m => m.short + " at " + size(m.key)
                    + (size(m.key) === screen ? " (your screen's full size)" : ""));
                let text = "";
                if (overnightModeCombo.currentIndex === 1) {
                    const p = s.prediction;
                    if (p && s.mode === "auto") {
                        if (p.history_days > 0) {
                            text += "Predicted for tonight: " + p.target + " ready (about "
                                    + Math.round(p.predicted_daily_cycles) + " cycled/day over "
                                    + p.history_days + "d; " + p.already_queued + " queued, "
                                    + p.to_draw + " to draw). ";
                        } else {
                            text += "Predicted for tonight: " + p.target + " ready (using default until a full day is logged; "
                                    + p.already_queued + " queued, " + p.to_draw + " to draw). ";
                        }
                    } else {
                        text += "Automatically predicts how many wallpapers you cycle each day and tops up the queue overnight. ";
                    }
                }
                if (drawn.length) {
                    text += "Drawn by " + drawn.join(", ") + ". ";
                }
                text += "Only while the screen is locked and the computer is plugged in and otherwise idle; "
                        + "each is queued for a time of day.";
                if (s.drawn_last_window !== undefined) {
                    text += " Last run: " + s.drawn_last_window + " drawn, " + s.waiting + " not shown yet.";
                }
                return text;
            }
        }

        Kirigami.InlineMessage {
            Kirigami.FormData.isSection: true
            Layout.fillWidth: true
            visible: true
            type: Kirigami.MessageType.Information
            text: "API keys are on the next page and are stored in KWallet."
        }
    }
}

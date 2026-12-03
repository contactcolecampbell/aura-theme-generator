/*
    Aura settings as a standard Plasma "Configure…" page (right-click → Configure Aura Wallpaper…).
    Settings live in aurad, so the page reads /api/config on open and posts it back on Apply.
    SPDX-License-Identifier: GPL-2.0-or-later
*/
import QtQuick
import QtQuick.Controls as QQC2
import QtQuick.Layouts
import org.kde.kirigami as Kirigami
import org.kde.kcmutils as KCM

KCM.SimpleKCM {
    id: page

    readonly property string apiBase: "http://127.0.0.1:49731"
    readonly property var providerIds: ["gemini", "anthropic", "openai", "ollama", "auto"]

    function load() {
        const xhr = new XMLHttpRequest();
        xhr.open("GET", apiBase + "/api/config");
        xhr.onreadystatechange = function() {
            if (xhr.readyState !== XMLHttpRequest.DONE || xhr.status !== 200) {
                return;
            }
            const cfg = JSON.parse(xhr.responseText) || {};
            if (cfg.interval_minutes !== undefined) {
                intervalSpin.value = Number(cfg.interval_minutes);
            }
            if (cfg.fade_duration_ms !== undefined) {
                fadeSpin.value = Number(cfg.fade_duration_ms);
            }
            localDirsField.text = (cfg.local_wallpaper_dirs || []).join(", ");
            smoothThemeCheck.checked = cfg.smooth_theme_transition !== false;
            gtk4Check.checked = cfg.sync_gtk4_accent !== false;
            konsoleCheck.checked = !!cfg.sync_konsole;
            alacrittyCheck.checked = !!cfg.sync_alacritty;
            const idx = providerIds.indexOf(String(cfg.llm_provider || "gemini").toLowerCase());
            providerCombo.currentIndex = Math.max(0, idx);
            ollamaCheck.checked = cfg.ollama_enabled !== false;
            visionCheck.checked = cfg.vision_vetting_enabled !== false;
            aiWallpapersCheck.checked = !!cfg.ai_wallpapers_enabled;
        };
        xhr.send();
    }

    // Plasma's configure dialog calls this on Apply / OK.
    function saveConfig() {
        const dirs = localDirsField.text.split(",").map(s => s.trim()).filter(s => s.length > 0);
        const xhr = new XMLHttpRequest();
        xhr.open("POST", apiBase + "/api/config");
        xhr.setRequestHeader("Content-Type", "application/json");
        xhr.send(JSON.stringify({
            interval_minutes: intervalSpin.value,
            fade_duration_ms: fadeSpin.value,
            local_wallpaper_dirs: dirs.length > 0 ? dirs : ["~/Pictures/Wallpapers"],
            smooth_theme_transition: smoothThemeCheck.checked,
            sync_gtk4_accent: gtk4Check.checked,
            sync_konsole: konsoleCheck.checked,
            sync_alacritty: alacrittyCheck.checked,
            llm_provider: providerIds[providerCombo.currentIndex] || "gemini",
            ollama_enabled: ollamaCheck.checked,
            vision_vetting_enabled: visionCheck.checked,
            ai_wallpapers_enabled: aiWallpapersCheck.checked
        }));
    }

    Component.onCompleted: load()

    Kirigami.FormLayout {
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
            }
        }

        Kirigami.Separator {
            Kirigami.FormData.isSection: true
            Kirigami.FormData.label: "Desktop colors"
        }

        QQC2.CheckBox {
            id: smoothThemeCheck
            Kirigami.FormData.label: "Transitions:"
            text: "Drift colors gradually after each change"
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

        Kirigami.InlineMessage {
            Kirigami.FormData.isSection: true
            Layout.fillWidth: true
            visible: true
            type: Kirigami.MessageType.Information
            text: "API keys are on the next page and are stored in KWallet."
        }
    }
}

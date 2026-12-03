/*
    Aura API keys as a standard Plasma "Configure…" page. Keys are written to KWallet by aurad;
    this page only shows whether each one is saved and lets you add, replace or remove it.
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
    property var llmKeys: ({})
    property var providers: []

    readonly property var services: [
        {id: "gemini", name: "Gemini", llm: true},
        {id: "anthropic", name: "Anthropic", llm: true},
        {id: "openai", name: "OpenAI", llm: true},
        {id: "unsplash", name: "Unsplash", llm: false},
        {id: "pexels", name: "Pexels", llm: false},
        {id: "pixabay", name: "Pixabay", llm: false},
        {id: "wallhaven", name: "Wallhaven", llm: false}
    ]

    function request(method, path, payload) {
        const xhr = new XMLHttpRequest();
        xhr.open(method, apiBase + path);
        if (payload) {
            xhr.setRequestHeader("Content-Type", "application/json");
        }
        xhr.onreadystatechange = function() {
            if (xhr.readyState !== XMLHttpRequest.DONE || xhr.status < 200 || xhr.status >= 300) {
                return;
            }
            const res = JSON.parse(xhr.responseText || "{}");
            if (res.llm && res.llm.llm_keys) {
                page.llmKeys = res.llm.llm_keys;
            }
            if (res.providers) {
                page.providers = res.providers;
            }
        };
        xhr.send(payload ? JSON.stringify(payload) : null);
    }

    function hasKey(svc) {
        if (svc.llm) {
            return !!page.llmKeys[svc.id];
        }
        for (let i = 0; i < page.providers.length; i++) {
            if (page.providers[i].name === svc.id) {
                return !!page.providers[i].has_key;
            }
        }
        return false;
    }

    Component.onCompleted: request("GET", "/api/providers", null)

    ColumnLayout {
        spacing: Kirigami.Units.largeSpacing

        Kirigami.InlineMessage {
            Layout.fillWidth: true
            visible: true
            type: Kirigami.MessageType.Information
            text: "Aura works without any keys. Keys are kept in KWallet and add AI curation and more wallpaper sources."
        }

        Kirigami.FormLayout {
            Layout.fillWidth: true

            Kirigami.Separator {
                Kirigami.FormData.isSection: true
                Kirigami.FormData.label: "AI curator"
            }

            Repeater {
                model: page.services.filter(s => s.llm)
                delegate: KeyRow {}
            }

            Kirigami.Separator {
                Kirigami.FormData.isSection: true
                Kirigami.FormData.label: "Wallpaper sources"
            }

            Repeater {
                model: page.services.filter(s => !s.llm)
                delegate: KeyRow {}
            }
        }
    }

    component KeyRow: RowLayout {
        id: row
        required property var modelData
        property bool editing: false
        property bool confirmRemove: false // removing asks once before it happens
        readonly property bool saved: page.hasKey(modelData)

        Kirigami.FormData.label: modelData.name + ":"
        spacing: Kirigami.Units.smallSpacing

        function commit() {
            const key = keyField.text.trim();
            if (key.length > 0) {
                page.request("POST", "/api/key", {provider: row.modelData.id, key: key});
            }
            keyField.text = "";
            row.editing = false;
        }

        // Fixed-width status cell so the buttons line up whether or not a key is saved.
        RowLayout {
            visible: !row.editing
            Layout.minimumWidth: Kirigami.Units.gridUnit * 7
            Layout.preferredWidth: Kirigami.Units.gridUnit * 7
            spacing: Kirigami.Units.smallSpacing

            Kirigami.Icon {
                implicitWidth: Kirigami.Units.iconSizes.small
                implicitHeight: Kirigami.Units.iconSizes.small
                source: "checkmark-symbolic"
                color: Kirigami.Theme.positiveTextColor
                isMask: true
                opacity: row.saved && !row.confirmRemove ? 1 : 0
            }

            QQC2.Label {
                Layout.fillWidth: true
                text: row.confirmRemove ? "Remove this key?" : (row.saved ? "Saved" : "Not set")
                color: row.confirmRemove ? Kirigami.Theme.negativeTextColor : Kirigami.Theme.textColor
                opacity: row.saved || row.confirmRemove ? 1.0 : 0.6
            }
        }

        QQC2.TextField {
            id: keyField
            visible: row.editing
            Layout.minimumWidth: Kirigami.Units.gridUnit * 14
            echoMode: TextInput.Password
            placeholderText: "Paste your " + row.modelData.name + " API key"
            onAccepted: row.commit()
        }

        QQC2.Button {
            Layout.minimumWidth: Kirigami.Units.gridUnit * 6
            text: row.editing ? "Save" : (row.confirmRemove ? "Remove" : (row.saved ? "Replace…" : "Add…"))
            icon.name: row.editing ? "document-save-symbolic" : (row.confirmRemove ? "edit-delete-symbolic" : "")
            onClicked: {
                if (row.editing) {
                    row.commit();
                } else if (row.confirmRemove) {
                    row.confirmRemove = false;
                    page.request("POST", "/api/key", {provider: row.modelData.id, key: ""});
                } else {
                    row.editing = true;
                }
            }
        }

        QQC2.ToolButton {
            // keep the slot so every row lines up; just hide it when there is nothing to remove
            opacity: (row.editing || row.saved) ? 1 : 0
            enabled: row.editing || row.saved
            icon.name: (row.editing || row.confirmRemove) ? "dialog-cancel-symbolic" : "edit-delete-symbolic"
            text: (row.editing || row.confirmRemove) ? "Cancel" : "Remove key"
            display: QQC2.AbstractButton.IconOnly
            QQC2.ToolTip.text: text
            QQC2.ToolTip.visible: hovered
            onClicked: {
                if (row.editing) {
                    keyField.text = "";
                    row.editing = false;
                } else {
                    row.confirmRemove = !row.confirmRemove;
                }
            }
        }
    }
}

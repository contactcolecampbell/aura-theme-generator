/*
    Aura API keys as a standard Plasma "Configure…" page. Keys are written to KWallet by aurad;
    this page only shows whether each one is saved and lets you add, replace or remove it.
    A key typed but not saved with its row's Save button counts as an unsaved change, so Plasma's
    Apply / OK save it too (and closing the dialog asks first).
    SPDX-License-Identifier: GPL-2.0-or-later
*/
import QtQuick
import QtQuick.Controls as QQC2
import QtQuick.Layouts
import org.kde.kirigami as Kirigami
import org.kde.kcmutils as KCM

KCM.SimpleKCM {
    id: page

    property string apiBase: "http://127.0.0.1:49731"
    property var llmKeys: ({})
    property var providers: []
    property var imageStatus: ({}) // Cloudflare / local generator status from aurad
    property int pendingEdits: 0 // rows with a key typed but not saved yet
    readonly property bool unsavedChanges: pendingEdits > 0
    property string requestError: ""
    // Spotify (optional): the Client ID lives in Aura's config; the connection in aurad.
    property string spotifyClientId: ""
    property var musicState: ({}) // /api/music/state (or /api/state's `music`)
    readonly property bool spotifyConnected: !!page.musicState.spotify_connected

    signal commitAll()

    // Plasma's configure dialog calls this on Apply / OK.
    function saveConfig() {
        page.commitAll();
    }

    readonly property var services: [
        {id: "gemini", name: "Gemini", llm: true},
        {id: "anthropic", name: "Anthropic", llm: true},
        {id: "openai", name: "OpenAI", llm: true},
        {id: "unsplash", name: "Unsplash", llm: false},
        {id: "pexels", name: "Pexels", llm: false},
        {id: "pixabay", name: "Pixabay", llm: false},
        {id: "wallhaven", name: "Wallhaven", llm: false}
    ]

    function request(method, path, payload, done) {
        const xhr = new XMLHttpRequest();
        xhr.open(method, apiBase + path);
        if (payload) {
            xhr.setRequestHeader("Content-Type", "application/json");
        }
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
                if (xhr.status === 0) {
                    page.requestError = "Aura's service (aurad) is not running, so keys cannot be read or saved.";
                    return;
                }
                const httpOk = xhr.status >= 200 && xhr.status < 300;
                if (!httpOk) {
                    page.requestError = "Aura could not do that: " + (res.error || "HTTP " + xhr.status);
                } else if (res.ok === false) {
                    page.requestError = res.error ? "Aura could not do that: " + res.error
                                                  : "KWallet did not store the key. Is the wallet open?";
                }
                if (res.llm && res.llm.llm_keys) {
                    page.llmKeys = res.llm.llm_keys;
                }
                if (res.providers) {
                    page.providers = res.providers;
                }
                if (res.image) {
                    page.imageStatus = res.image;
                }
                if (done && httpOk) {
                    done(res);
                }
            } catch (e) {
                // the dialog was closed (OK) before aurad answered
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

    // /api/music/state, falling back to /api/state's `music` with an aurad that lacks the route.
    function fetchMusicState() {
        const xhr = new XMLHttpRequest();
        xhr.open("GET", apiBase + "/api/music/state");
        xhr.onreadystatechange = function() {
            if (xhr.readyState !== XMLHttpRequest.DONE) {
                return;
            }
            try {
                if (xhr.status === 200) {
                    const res = JSON.parse(xhr.responseText || "{}") || {};
                    page.musicState = res.music || res;
                } else if (xhr.status !== 0) {
                    page.request("GET", "/api/state", null, function(st) {
                        page.musicState = st.music || {};
                    });
                }
            } catch (e) {
                // the dialog was closed before aurad answered
            }
        };
        xhr.send();
    }

    function fetchSpotifyConfig() {
        page.request("GET", "/api/config", null, function(cfg) {
            page.spotifyClientId = String(cfg.spotify_client_id || "");
        });
    }

    Component.onCompleted: {
        request("GET", "/api/providers", null);
        fetchSpotifyConfig();
        fetchMusicState();
    }

    ColumnLayout {
        spacing: Kirigami.Units.largeSpacing

        Kirigami.InlineMessage {
            Layout.fillWidth: true
            visible: page.requestError !== ""
            type: Kirigami.MessageType.Error
            text: page.requestError
        }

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
                Kirigami.FormData.label: "Image generation"
            }

            CloudflareRow {}

            Kirigami.Separator {
                Kirigami.FormData.isSection: true
                Kirigami.FormData.label: "Wallpaper sources"
            }

            Repeater {
                model: page.services.filter(s => !s.llm)
                delegate: KeyRow {}
            }

            Kirigami.Separator {
                Kirigami.FormData.isSection: true
                Kirigami.FormData.label: "Music (Optional)"
            }

            SpotifyRow {}
        }
    }

    component KeyRow: RowLayout {
        id: row
        required property var modelData
        property bool editing: false
        property bool confirmRemove: false // removing asks once before it happens
        readonly property bool saved: page.hasKey(modelData)
        readonly property bool pending: row.editing && keyField.text.trim().length > 0

        Kirigami.FormData.label: modelData.name + ":"
        spacing: Kirigami.Units.smallSpacing

        onPendingChanged: page.pendingEdits += pending ? 1 : -1

        Connections {
            target: page
            function onCommitAll() {
                if (row.pending) {
                    row.commit();
                }
            }
        }

        function commit() {
            page.requestError = "";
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
                    page.requestError = "";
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
    // Cloudflare Workers AI needs an account ID (not secret, kept in Aura's config) and an API token
    // (kept in KWallet). Its free daily allowance covers about 6 photoreal FLUX.2 images.
    component CloudflareRow: ColumnLayout {
        id: cf
        property bool editing: false
        property bool confirmRemove: false
        readonly property bool saved: !!page.imageStatus.cloudflare
        readonly property bool pending: cf.editing && (tokenField.text.trim().length > 0
            || accountField.text.trim() !== String(page.imageStatus.cloudflare_account_id || ""))

        Kirigami.FormData.label: "Cloudflare Workers AI:"
        Kirigami.FormData.labelAlignment: Qt.AlignTop
        spacing: Kirigami.Units.smallSpacing

        onPendingChanged: page.pendingEdits += pending ? 1 : -1

        Connections {
            target: page
            function onCommitAll() {
                if (cf.pending) {
                    cf.commit();
                }
            }
        }

        function commit() {
            page.requestError = "";
            const account = accountField.text.trim();
            const token = tokenField.text.trim();
            const saveToken = function() {
                if (token.length > 0) {
                    page.request("POST", "/api/key", {provider: "cloudflare", key: token});
                } else {
                    page.request("GET", "/api/providers", null);
                }
            };
            if (account.length > 0) {
                page.request("POST", "/api/config", {cloudflare_account_id: account}, saveToken);
            } else {
                saveToken();
            }
            tokenField.text = "";
            cf.editing = false;
        }

        RowLayout {
            spacing: Kirigami.Units.smallSpacing

            RowLayout {
                visible: !cf.editing
                Layout.minimumWidth: Kirigami.Units.gridUnit * 7
                Layout.preferredWidth: Kirigami.Units.gridUnit * 7
                spacing: Kirigami.Units.smallSpacing

                Kirigami.Icon {
                    implicitWidth: Kirigami.Units.iconSizes.small
                    implicitHeight: Kirigami.Units.iconSizes.small
                    source: "checkmark-symbolic"
                    color: Kirigami.Theme.positiveTextColor
                    isMask: true
                    opacity: cf.saved && !cf.confirmRemove ? 1 : 0
                }

                QQC2.Label {
                    Layout.fillWidth: true
                    text: cf.confirmRemove ? "Remove this key?" : (cf.saved ? "Saved" : "Not set")
                    color: cf.confirmRemove ? Kirigami.Theme.negativeTextColor : Kirigami.Theme.textColor
                    opacity: cf.saved || cf.confirmRemove ? 1.0 : 0.6
                }
            }

            QQC2.TextField {
                id: accountField
                visible: cf.editing
                Layout.minimumWidth: Kirigami.Units.gridUnit * 14
                placeholderText: "Account ID"
                text: page.imageStatus.cloudflare_account_id || ""
            }

            QQC2.Button {
                Layout.minimumWidth: Kirigami.Units.gridUnit * 6
                text: cf.editing ? "Save" : (cf.confirmRemove ? "Remove" : (cf.saved ? "Replace…" : "Add…"))
                icon.name: cf.editing ? "document-save-symbolic" : (cf.confirmRemove ? "edit-delete-symbolic" : "")
                onClicked: {
                    if (cf.editing) {
                        cf.commit();
                    } else if (cf.confirmRemove) {
                        cf.confirmRemove = false;
                        page.requestError = "";
                        page.request("POST", "/api/key", {provider: "cloudflare", key: ""});
                    } else {
                        cf.editing = true;
                    }
                }
            }

            QQC2.ToolButton {
                opacity: (cf.editing || cf.saved) ? 1 : 0
                enabled: cf.editing || cf.saved
                icon.name: (cf.editing || cf.confirmRemove) ? "dialog-cancel-symbolic" : "edit-delete-symbolic"
                text: (cf.editing || cf.confirmRemove) ? "Cancel" : "Remove key"
                display: QQC2.AbstractButton.IconOnly
                QQC2.ToolTip.text: text
                QQC2.ToolTip.visible: hovered
                onClicked: {
                    if (cf.editing) {
                        tokenField.text = "";
                        accountField.text = Qt.binding(() => page.imageStatus.cloudflare_account_id || "");
                        cf.editing = false;
                    } else {
                        cf.confirmRemove = !cf.confirmRemove;
                    }
                }
            }
        }

        QQC2.TextField {
            id: tokenField
            visible: cf.editing
            Layout.minimumWidth: Kirigami.Units.gridUnit * 14
            echoMode: TextInput.Password
            placeholderText: "API token"
            onAccepted: cf.commit()
        }

        QQC2.Label {
            visible: cf.editing || !cf.saved
            Layout.maximumWidth: Kirigami.Units.gridUnit * 22
            wrapMode: Text.WordWrap
            font: Kirigami.Theme.smallFont
            opacity: 0.75
            textFormat: Text.StyledText
            text: "Free: about 6 photoreal FLUX.2 wallpapers a day, tried after Gemini and OpenAI. "
                  + "<a href=\"https://dash.cloudflare.com/profile/api-tokens\">Create a token</a> "
                  + "with Workers AI access; your account ID is on the Cloudflare dashboard."
            onLinkActivated: link => Qt.openUrlExternally(link)
        }
    }

    // Spotify Web API: optional. Spotify (desktop or web) and YouTube already work through the
    // local media controls; connecting only adds playlist/album seeding and Spotify Connect playback.
    component SpotifyRow: ColumnLayout {
        id: sp
        property bool editing: false
        property bool awaitingAuth: false // the browser is open on Spotify's sign-in page
        readonly property bool hasClientId: page.spotifyClientId !== "" || !!page.musicState.spotify_client_id_set
        readonly property bool pending: sp.editing && clientField.text.trim() !== page.spotifyClientId

        Kirigami.FormData.label: "Spotify Web API:"
        Kirigami.FormData.labelAlignment: Qt.AlignTop
        spacing: Kirigami.Units.smallSpacing

        onPendingChanged: page.pendingEdits += pending ? 1 : -1

        Connections {
            target: page
            function onCommitAll() {
                if (sp.pending) {
                    sp.commit();
                }
            }
            function onSpotifyConnectedChanged() {
                if (page.spotifyConnected) {
                    sp.awaitingAuth = false;
                }
            }
        }

        // While you sign in to Spotify in the browser, check every few seconds (for up to 3 minutes).
        Timer {
            interval: 3000
            repeat: true
            running: sp.awaitingAuth
            property int ticks: 0
            onRunningChanged: ticks = 0
            onTriggered: {
                ticks += 1;
                page.fetchMusicState();
                if (ticks >= 60) {
                    sp.awaitingAuth = false;
                }
            }
        }

        function commit() {
            page.requestError = "";
            const id = clientField.text.trim();
            page.request("POST", "/api/config", {spotify_client_id: id}, function(res) {
                page.spotifyClientId = String((res.config && res.config.spotify_client_id) || id);
                page.fetchMusicState();
            });
            sp.editing = false;
        }

        function connect() {
            page.requestError = "";
            page.request("POST", "/api/music/spotify/auth_start", {}, function(res) {
                if (res.ok !== false && res.auth_url) {
                    sp.awaitingAuth = true;
                    Qt.openUrlExternally(res.auth_url);
                }
            });
        }

        function disconnect() {
            page.requestError = "";
            page.request("POST", "/api/music/spotify/disconnect", {}, function(res) {
                if (res.state && res.state.music) {
                    page.musicState = res.state.music;
                } else {
                    page.fetchMusicState();
                }
            });
        }

        RowLayout {
            spacing: Kirigami.Units.smallSpacing

            RowLayout {
                visible: !sp.editing
                Layout.minimumWidth: Kirigami.Units.gridUnit * 7
                Layout.preferredWidth: Kirigami.Units.gridUnit * 7
                spacing: Kirigami.Units.smallSpacing

                Kirigami.Icon {
                    implicitWidth: Kirigami.Units.iconSizes.small
                    implicitHeight: Kirigami.Units.iconSizes.small
                    source: "checkmark-symbolic"
                    color: Kirigami.Theme.positiveTextColor
                    isMask: true
                    opacity: page.spotifyConnected ? 1 : 0
                }

                QQC2.Label {
                    Layout.fillWidth: true
                    text: page.spotifyConnected ? "Connected"
                          : (sp.awaitingAuth ? "Waiting for Spotify…" : (sp.hasClientId ? "Not connected" : "Not set"))
                    opacity: page.spotifyConnected ? 1.0 : 0.6
                    elide: Text.ElideRight
                }
            }

            QQC2.TextField {
                id: clientField
                visible: sp.editing
                Layout.minimumWidth: Kirigami.Units.gridUnit * 14
                placeholderText: "Client ID of your Spotify app"
                onAccepted: sp.commit()
            }

            QQC2.Button {
                Layout.minimumWidth: Kirigami.Units.gridUnit * 6
                visible: sp.editing || !sp.hasClientId || page.spotifyConnected
                text: sp.editing ? "Save" : (page.spotifyConnected ? "Disconnect" : "Add…")
                icon.name: sp.editing ? "document-save-symbolic" : (page.spotifyConnected ? "network-disconnect-symbolic" : "")
                onClicked: {
                    if (sp.editing) {
                        sp.commit();
                    } else if (page.spotifyConnected) {
                        sp.disconnect();
                    } else {
                        clientField.text = page.spotifyClientId;
                        sp.editing = true;
                        clientField.forceActiveFocus();
                    }
                }
            }

            QQC2.Button {
                Layout.minimumWidth: Kirigami.Units.gridUnit * 6
                visible: !sp.editing && sp.hasClientId && !page.spotifyConnected
                text: "Connect Spotify"
                icon.name: "network-connect-symbolic"
                enabled: !sp.awaitingAuth
                onClicked: sp.connect()
            }

            QQC2.ToolButton {
                // keep the slot so this row lines up with the key rows above
                opacity: (sp.editing || (sp.hasClientId && !page.spotifyConnected)) ? 1 : 0
                enabled: sp.editing || (sp.hasClientId && !page.spotifyConnected)
                icon.name: sp.editing ? "dialog-cancel-symbolic" : "document-edit-symbolic"
                text: sp.editing ? "Cancel" : "Change Client ID"
                display: QQC2.AbstractButton.IconOnly
                QQC2.ToolTip.text: text
                QQC2.ToolTip.visible: hovered
                onClicked: {
                    if (sp.editing) {
                        clientField.text = page.spotifyClientId;
                        sp.editing = false;
                    } else {
                        clientField.text = page.spotifyClientId;
                        sp.editing = true;
                        clientField.forceActiveFocus();
                    }
                }
            }
        }

        QQC2.Label {
            Layout.maximumWidth: Kirigami.Units.gridUnit * 22
            wrapMode: Text.WordWrap
            font: Kirigami.Theme.smallFont
            opacity: 0.75
            textFormat: Text.StyledText
            text: "Not needed for live music: Spotify (desktop or web) and YouTube already work on this computer "
                  + "with no keys. Connecting only adds themes from a playlist or album link and Spotify Connect playback. "
                  + (page.spotifyConnected ? ""
                     : "<a href=\"https://developer.spotify.com/dashboard\">Create an app</a> and paste its Client ID.")
            onLinkActivated: link => Qt.openUrlExternally(link)
        }
    }
}

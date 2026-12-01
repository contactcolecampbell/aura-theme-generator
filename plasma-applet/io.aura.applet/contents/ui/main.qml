/*
    SPDX-License-Identifier: GPL-2.0-or-later
*/
import QtQuick
import QtQuick.Layouts
import QtWebSockets
import org.kde.kirigami as Kirigami
import org.kde.plasma.core as PlasmaCore
import org.kde.plasma.plasmoid

PlasmoidItem {
    id: root

    readonly property string apiBase: "http://127.0.0.1:49731"
    readonly property string wsUrl: "ws://127.0.0.1:49731/ws"

    property var auraState: null
    property var auraConfig: ({})
    property var providerList: []
    property bool daemonOnline: false
    property bool busy: false
    property bool showSettings: false
    property string statusNotice: ""

    Plasmoid.status: PlasmaCore.Types.ActiveStatus
    Plasmoid.icon: "aura-symbolic"
    Plasmoid.title: "Aura Wallpaper"

    toolTipMainText: {
        if (!daemonOnline || !auraState) {
            return "Aura Wallpaper (connecting…)";
        }
        const themeName = auraState.active_theme ? auraState.active_theme.name : "Aura";
        const phase = auraState.solar ? auraState.solar.phase : "auto";
        return "Aura — " + themeName + " (" + phase + ")";
    }

    toolTipSubText: {
        if (!daemonOnline || !auraState) {
            return "Click to open controls";
        }
        const wp = auraState.current_wallpaper;
        return wp && wp.title ? wp.title : "Ready";
    }

    function applyStatePayload(obj) {
        if (!obj || typeof obj !== "object") {
            return;
        }
        if (obj.active_theme) {
            auraState = obj;
            daemonOnline = true;
            statusNotice = obj.last_error ? String(obj.last_error) : "";
        } else if (obj.state && obj.state.active_theme) {
            auraState = obj.state;
            daemonOnline = true;
            statusNotice = obj.error ? String(obj.error) : (obj.state.last_error ? String(obj.state.last_error) : "");
        } else if (obj.error) {
            statusNotice = String(obj.error);
        }
    }

    function getApi(path, onOk) {
        const xhr = new XMLHttpRequest();
        xhr.open("GET", apiBase + path);
        xhr.onreadystatechange = function() {
            if (xhr.readyState === XMLHttpRequest.DONE) {
                if (xhr.status >= 200 && xhr.status < 300) {
                    try {
                        const parsed = JSON.parse(xhr.responseText);
                        onOk(parsed);
                    } catch (e) {
                        console.warn("Aura GET parse error:", e);
                    }
                }
            }
        };
        xhr.send();
    }

    function postApi(path, payload, markBusy, onDone) {
        if (markBusy) {
            busy = true;
        }
        const xhr = new XMLHttpRequest();
        xhr.open("POST", apiBase + path);
        xhr.setRequestHeader("Content-Type", "application/json");
        xhr.onreadystatechange = function() {
            if (xhr.readyState === XMLHttpRequest.DONE) {
                if (markBusy) {
                    busy = false;
                }
                if (xhr.status >= 200 && xhr.status < 300) {
                    daemonOnline = true;
                    try {
                        const parsed = JSON.parse(xhr.responseText);
                        applyStatePayload(parsed);
                        if (onDone) {
                            onDone(parsed);
                        }
                    } catch (e) {
                        console.warn("Aura POST parse error:", e);
                    }
                } else {
                    statusNotice = "Aura daemon unavailable (HTTP " + xhr.status + ")";
                }
            }
        };
        xhr.send(JSON.stringify(payload || {}));
    }

    function fetchState() {
        getApi("/api/state", function(parsed) {
            applyStatePayload(parsed);
        });
    }

    function fetchSettings() {
        getApi("/api/config", function(parsed) {
            auraConfig = parsed || {};
        });
        getApi("/api/providers", function(parsed) {
            providerList = (parsed && parsed.providers) ? parsed.providers : [];
        });
    }

    WebSocket {
        id: stateSocket
        url: root.wsUrl
        active: true
        onTextMessageReceived: function(message) {
            try {
                const parsed = JSON.parse(message);
                root.applyStatePayload(parsed);
                root.busy = false;
            } catch (e) {
                console.warn("Aura WS parse error:", e);
            }
        }
        onStatusChanged: function() {
            if (status === WebSocket.Open) {
                root.daemonOnline = true;
            } else if (status === WebSocket.Error || status === WebSocket.Closed) {
                root.daemonOnline = false;
            }
        }
    }

    Timer {
        id: reconnectTimer
        interval: 3000
        repeat: true
        running: stateSocket.status !== WebSocket.Open
        onTriggered: {
            stateSocket.active = false;
            stateSocket.active = true;
            root.fetchState();
        }
    }

    onExpandedChanged: {
        if (root.expanded) {
            root.fetchState();
            if (root.showSettings) {
                root.fetchSettings();
            }
        }
    }

    Component.onCompleted: fetchState()

    Plasmoid.contextualActions: [
        PlasmaCore.Action {
            text: "Next Wallpaper"
            icon.name: "go-next"
            onTriggered: root.postApi("/api/next", {}, true)
        },
        PlasmaCore.Action {
            text: "Thumbs Up"
            icon.name: "thumbs-up"
            onTriggered: root.postApi("/api/vote", {vote: 1, reason: ""}, false)
        },
        PlasmaCore.Action {
            text: "Thumbs Down & Skip"
            icon.name: "thumbs-down"
            onTriggered: root.postApi("/api/vote", {vote: -1, reason: ""}, true)
        },
        PlasmaCore.Action {
            text: (root.auraState && root.auraState.paused) ? "Resume Rotation" : "Pause 1 Hour"
            icon.name: (root.auraState && root.auraState.paused) ? "media-playback-start" : "media-playback-pause"
            onTriggered: {
                const paused = !!(root.auraState && root.auraState.paused);
                root.postApi("/api/pause", {minutes: paused ? 0 : 60}, false);
            }
        },
        PlasmaCore.Action {
            text: "Restore Original Desktop"
            icon.name: "edit-undo"
            onTriggered: root.postApi("/api/restore", {}, false)
        }
    ]

    compactRepresentation: MouseArea {
        id: compactMouse
        Layout.minimumWidth: Kirigami.Units.iconSizes.smallMedium + 8
        Layout.preferredWidth: Kirigami.Units.iconSizes.medium + 8
        Layout.fillHeight: true
        acceptedButtons: Qt.LeftButton | Qt.MiddleButton
        onClicked: function(mouse) {
            if (mouse.button === Qt.MiddleButton) {
                root.postApi("/api/next", {}, true);
            } else {
                root.expanded = !root.expanded;
            }
        }

        Kirigami.Icon {
            width: Kirigami.Units.iconSizes.smallMedium
            height: Kirigami.Units.iconSizes.smallMedium
            anchors.centerIn: parent
            source: Plasmoid.icon
            isMask: true
            color: Kirigami.Theme.textColor
        }
    }

    fullRepresentation: FullRepresentation {
        plasmoidRoot: root
    }
}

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
    property var savedWallpapers: []
    property var chatMessages: []
    property var llmStatus: ({})
    property bool daemonOnline: false
    property bool busy: false
    property bool chatBusy: false
    property string activeTab: "chat"  // "chat" | "saved" | "controls" | "settings"
    // Chat needs an AI model, so a photos-only setup opens on Controls instead. Decided once,
    // when the AI status first arrives, and never after the person has picked a tab themselves.
    property bool _startTabSettled: false
    property string statusNotice: ""
    property string _lastChatThemeSlug: ""
    property int _lastFavCount: -1
    // Last "Never show" ({id, title}), kept briefly so the popup can offer Undo.
    property var lastBan: null
    // Wallpapers marked "Never show" (Saved tab → eye button).
    property var hiddenWallpapers: []
    // Where the last "Why?" note was learned, shown briefly in the note field.
    property string noteConfirmation: ""
    property real _shownNoteAt: 0

    // ---- Live music ----
    // auraState.music, or null with an older aurad.
    readonly property var musicState: (auraState && auraState.music) ? auraState.music : null
    // The active theme as listed in auraState.themes (that entry carries `music`), else active_theme.
    readonly property var activeThemeFull: {
        const st = auraState;
        if (!st || !st.active_theme) {
            return null;
        }
        const slug = String(st.active_theme.slug || "");
        const list = st.themes || [];
        for (let i = 0; i < list.length; i++) {
            if (list[i] && String(list[i].slug || "") === slug) {
                return list[i];
            }
        }
        return st.active_theme;
    }
    readonly property bool musicReactive: isMusicReactiveTheme(activeThemeFull)
    // Something is playing (or just paused) and the active theme follows it.
    readonly property bool musicLive: {
        const m = musicState;
        if (!musicReactive || !m || m.enabled === false) {
            return false;
        }
        return !!m.active || ["listening", "paused_grace", "settling"].indexOf(String(m.status || "")) >= 0;
    }
    // A short confirmation after a music action ("Saved “Night Drive”"), cleared after a few seconds.
    property string musicNotice: ""
    // Last "Not music" ({id, label}), kept briefly so the popup can offer Undo.
    property var lastMusicIgnore: null

    function isMusicReactiveTheme(theme) {
        return !!(theme && (theme.kind === "music" || (theme.music && theme.music.react_to_music)));
    }

    function flashMusicNotice(text) {
        musicNotice = String(text || "");
        musicNoticeTimer.restart();
    }

    Timer {
        id: musicNoticeTimer
        interval: 6000
        onTriggered: root.musicNotice = ""
    }

    Timer {
        id: musicIgnoreTimer
        interval: 10000
        onTriggered: root.lastMusicIgnore = null
    }

    onAuraStateChanged: {
        const note = auraState ? auraState.last_note : null;
        if (!note || Number(note.at) <= _shownNoteAt) {
            return;
        }
        _shownNoteAt = Number(note.at);
        if (Date.now() / 1000 - _shownNoteAt > 20) {
            return; // an old note from before the popup opened
        }
        const theme = String(note.theme || "this theme");
        noteConfirmation = note.scope === "global" ? "Noted for all themes"
                         : (note.scope === "theme" ? "Noted for " + theme
                                                   : "Noted for " + theme + " and all themes");
        noteTimer.restart();
    }

    Timer {
        id: noteTimer
        interval: 6000
        onTriggered: root.noteConfirmation = ""
    }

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
        const wpLine = wp && wp.title ? wp.title : "Ready";
        const track = (musicLive && musicState && musicState.track) ? musicState.track : null;
        if (!track || !track.title) {
            return wpLine;
        }
        return wpLine + "\n♪ " + track.title + (track.artist ? " — " + track.artist : "");
    }

    function applyStatePayload(obj) {
        if (!obj || typeof obj !== "object") {
            return;
        }
        if (obj.config && typeof obj.config === "object") {
            auraConfig = obj.config;
        }
        const hasInlineFavs = !!(obj.favorites && Array.isArray(obj.favorites));
        if (hasInlineFavs) {
            savedWallpapers = obj.favorites;
        }
        if (obj.active_theme) {
            auraState = obj;
            daemonOnline = true;
            if (obj.llm) {
                llmStatus = obj.llm;
            }
            statusNotice = obj.last_error ? String(obj.last_error) : "";
            const newSlug = String(obj.active_theme.slug || "");
            if (newSlug && newSlug !== _lastChatThemeSlug) {
                _lastChatThemeSlug = newSlug;
                fetchChat();
            }
        } else if (obj.state && obj.state.active_theme) {
            auraState = obj.state;
            daemonOnline = true;
            if (obj.state.llm) {
                llmStatus = obj.state.llm;
            }
            statusNotice = obj.error ? String(obj.error) : (obj.state.last_error ? String(obj.state.last_error) : "");
            const newSlug2 = String(obj.state.active_theme.slug || "");
            if (newSlug2 && newSlug2 !== _lastChatThemeSlug) {
                _lastChatThemeSlug = newSlug2;
                fetchChat();
            }
        } else if (obj.error) {
            statusNotice = String(obj.error);
        }
        const favCount = (auraState && auraState.favorites_count !== undefined) ? Number(auraState.favorites_count) : -1;
        if (favCount >= 0 && favCount !== _lastFavCount) {
            _lastFavCount = favCount;
            if (!hasInlineFavs) {
                fetchFavorites();
            }
        }
        if (obj.messages) {
            chatMessages = obj.messages;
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

    function postApi(path, payload, markBusy, onDone, onError) {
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
                        if (onError) {
                            onError(e);
                        }
                    }
                } else {
                    statusNotice = "Aura daemon unavailable (HTTP " + xhr.status + ")";
                    if (onError) {
                        onError(xhr.status);
                    }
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
            if (parsed && parsed.llm) {
                llmStatus = parsed.llm;
            }
        });
    }

    function fetchChat() {
        getApi("/api/chat?limit=30", function(parsed) {
            if (parsed && parsed.messages) {
                chatMessages = parsed.messages;
            }
            if (parsed && parsed.llm) {
                llmStatus = parsed.llm;
            }
        });
    }

    function sendChat(msg) {
        const cleaned = String(msg || "").trim();
        if (!cleaned || chatBusy) {
            return;
        }
        chatBusy = true;
        postApi("/api/chat", {message: cleaned}, false, function(parsed) {
            chatBusy = false;
            if (parsed && parsed.messages) {
                chatMessages = parsed.messages;
            }
        }, function() {
            chatBusy = false;
        });
    }

    function clearChat() {
        postApi("/api/chat/clear", {}, false, function(parsed) {
            chatMessages = (parsed && parsed.messages) ? parsed.messages : [];
        });
    }

    function applyWallpaperId(wpId) {
        postApi("/api/apply_wallpaper", {id: Number(wpId)}, true);
    }

    function fetchFavorites() {
        getApi("/api/favorites", function(parsed) {
            if (parsed && parsed.favorites) {
                savedWallpapers = parsed.favorites;
            }
        });
    }

    function unfavoriteWallpaper(wpId) {
        postApi("/api/unfavorite", {id: Number(wpId)}, false, function(parsed) {
            if (parsed && parsed.favorites) {
                savedWallpapers = parsed.favorites;
            }
        });
    }

    function fetchHidden() {
        getApi("/api/hidden", function(parsed) {
            hiddenWallpapers = (parsed && parsed.hidden) ? parsed.hidden : [];
        });
    }

    function unhideWallpaper(wpId) {
        postApi("/api/unhide", {id: Number(wpId)}, false, function(parsed) {
            if (parsed && parsed.hidden) {
                hiddenWallpapers = parsed.hidden;
            }
        });
    }

    // "Never show": bans everywhere and skips; the daemon keeps the files for the Undo window.
    function banCurrent(reason) {
        const wp = auraState ? auraState.current_wallpaper : null;
        const title = wp && wp.title ? String(wp.title) : "";
        postApi("/api/vote", {vote: -1, reason: reason || ""}, true, function(res) {
            if (res && res.banned_id !== undefined) {
                lastBan = {id: Number(res.banned_id), title: title};
                undoTimer.interval = Math.round(Number(res.undo_seconds || 10) * 1000);
                undoTimer.restart();
            }
        });
    }

    function undoBan() {
        if (!lastBan) {
            return;
        }
        const id = lastBan.id;
        lastBan = null;
        undoTimer.stop();
        postApi("/api/undo_ban", {id: id}, true);
    }

    Timer {
        id: undoTimer
        interval: 10000
        onTriggered: root.lastBan = null
    }

    // ---- Live music actions (aurad /api/music/*) ----

    // POST a music action; an {ok: false} answer shows its error as the music notice.
    function postMusic(path, payload, onDone) {
        postApi(path, payload, false, function(res) {
            if (res && res.ok === false) {
                flashMusicNotice(res.error ? String(res.error) : "Aura could not do that.");
            } else if (onDone) {
                onDone(res || {});
            }
        });
    }

    // mode: "snapshot" freezes the current mood; "linked" keeps following live music.
    function saveMusicTheme(name, mode, reactToMusic, activate) {
        const payload = {
            mode: mode === "linked" ? "linked" : "snapshot",
            react_to_music: !!reactToMusic
        };
        const cleaned = String(name || "").trim();
        if (cleaned) {
            payload.name = cleaned;
        }
        if (activate !== undefined) {
            payload.activate = !!activate;
        }
        postMusic("/api/music/save_theme", payload, function(res) {
            const saved = (res.theme && res.theme.name) ? String(res.theme.name) : cleaned;
            flashMusicNotice(saved ? ("Saved “" + saved + "”") : "Saved as a theme");
        });
    }

    // "Not music": ignores the source, channel or artist playing now.
    function ignoreCurrentMusic() {
        const m = musicState;
        const track = (m && m.track) ? m.track : null;
        const label = (track && (track.artist || track.title)) ? String(track.artist || track.title)
                                                               : String((m && m.player_name) || "this source");
        postMusic("/api/music/ignore", {}, function(res) {
            const ign = res.ignored || null;
            if (ign && ign.id !== undefined) {
                lastMusicIgnore = {id: ign.id, label: String(ign.label || label)};
                musicIgnoreTimer.restart();
            }
            flashMusicNotice("Not treating " + label + " as music");
        });
    }

    function unignoreMusicSource(id) {
        if (lastMusicIgnore && String(lastMusicIgnore.id) === String(id)) {
            lastMusicIgnore = null;
            musicIgnoreTimer.stop();
        }
        postMusic("/api/music/unignore", {id: id});
    }

    // overrideSolar is optional; leave it out to keep the theme's current setting.
    function setThemeMusicReact(slug, react, overrideSolar) {
        const payload = {react_to_music: !!react};
        if (slug) {
            payload.slug = String(slug);
        }
        if (typeof overrideSolar === "boolean") {
            payload.override_solar = overrideSolar;
        }
        postMusic("/api/music/react", payload);
    }

    // With a URL, seeds a theme from a Spotify playlist or album; without one, from what plays now.
    function seedMusicTheme(url, name, mode) {
        const link = String(url || "").trim();
        const payload = {
            source: link ? "spotify_url" : "current",
            mode: mode === "linked" ? "linked" : "snapshot"
        };
        if (link) {
            payload.url = link;
        }
        const cleaned = String(name || "").trim();
        if (cleaned) {
            payload.name = cleaned;
        }
        postMusic("/api/music/seed", payload, function(res) {
            const made = (res.theme && res.theme.name) ? String(res.theme.name) : cleaned;
            flashMusicNotice(made ? ("Created “" + made + "”") : "Created a theme from that music");
        });
    }

    onLlmStatusChanged: {
        if (_startTabSettled) {
            return;
        }
        const provider = String((llmStatus || {}).active_provider || "");
        if (!provider) {
            return;  // not known yet
        }
        _startTabSettled = true;
        if (provider === "none" && activeTab === "chat") {
            activeTab = "controls";
        }
    }

    onActiveTabChanged: {
        _startTabSettled = true;
        if (activeTab === "chat") {
            fetchChat();
        } else if (activeTab === "saved") {
            fetchFavorites();
        } else if (activeTab === "settings") {
            fetchSettings();
        }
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
            if (root.activeTab === "settings") {
                root.fetchSettings();
            } else if (root.activeTab === "saved") {
                root.fetchFavorites();
            } else if (root.activeTab === "chat") {
                root.fetchChat();
            }
        }
    }

    Component.onCompleted: {
        fetchState();
        fetchSettings();
        fetchFavorites();
        fetchChat();
    }

    Plasmoid.contextualActions: [
        PlasmaCore.Action {
            text: "Next Wallpaper"
            icon.name: "media-skip-forward-symbolic"
            onTriggered: root.postApi("/api/next", {}, true)
        },
        PlasmaCore.Action {
            text: "Save Wallpaper"
            icon.name: "starred-symbolic"
            onTriggered: root.postApi("/api/vote", {vote: 1, reason: ""}, false)
        },
        PlasmaCore.Action {
            text: "Never Show Again"
            icon.name: "view-hidden-symbolic"
            onTriggered: root.banCurrent("")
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

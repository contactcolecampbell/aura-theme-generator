/*
    SPDX-License-Identifier: GPL-2.0-or-later
*/
import QtQuick
import QtQuick.Window
import org.kde.plasma.plasmoid

WallpaperItem {
    id: root

    readonly property string configuredImage: String(root.configuration.Image || "")
    readonly property int configuredFadeDuration: Math.max(100, Number(root.configuration.FadeDuration) || 1800)

    property int activeSlot: 0
    property int pendingSlot: -1
    property string displayedUrl: ""
    property string pendingUrl: ""

    onConfiguredImageChanged: Qt.callLater(root.applyConfiguredImage)

    function normalizeUrl(raw) {
        if (!raw) {
            return "";
        }
        const s = String(raw).trim();
        if (!s || s === "null" || s === "undefined") {
            return "";
        }
        if (s.indexOf("://") !== -1) {
            return s;
        }
        return "file://" + s;
    }

    function qtFillMode() {
        switch (Number(root.configuration.FillMode)) {
        case 0:
            return Image.Stretch;
        case 1:
            return Image.PreserveAspectFit;
        case 3:
            return Image.Tile;
        case 6:
            return Image.Pad;
        default:
            return Image.PreserveAspectCrop;
        }
    }

    function slotItem(idx) {
        return idx === 0 ? slot0 : slot1;
    }

    function finishPendingImmediately() {
        if (fadeAnim.running) {
            fadeAnim.stop();
        }
        if (root.pendingSlot >= 0) {
            const oldSlot = root.activeSlot;
            const inc = root.slotItem(root.pendingSlot);
            const out = root.slotItem(oldSlot);
            if (inc.status === Image.Ready) {
                inc.opacity = 1.0;
                inc.z = 1;
                out.opacity = 0.0;
                out.z = 0;
                out.source = "";
                root.activeSlot = root.pendingSlot;
                root.displayedUrl = root.pendingUrl;
            } else {
                inc.opacity = 0.0;
                inc.z = 0;
                inc.source = "";
            }
            root.pendingSlot = -1;
            root.pendingUrl = "";
        }
    }

    function startCrossfadeIfReady(slotIdx) {
        if (slotIdx !== root.pendingSlot) {
            return;
        }
        const incoming = root.slotItem(slotIdx);
        if (incoming.status === Image.Loading) {
            return;
        }
        root.loading = false;
        if (incoming.status !== Image.Ready) {
            console.warn("io.aura.fade failed loading wallpaper:", root.pendingUrl);
            incoming.source = "";
            incoming.opacity = 0.0;
            incoming.z = 0;
            root.pendingSlot = -1;
            root.pendingUrl = "";
            return;
        }
        const outgoing = root.slotItem(root.activeSlot);
        outgoing.z = 1;
        outgoing.opacity = 1.0;
        incoming.z = 2;
        incoming.opacity = 0.0;

        console.info("io.aura.fade: crossfade start ->", root.pendingUrl);
        fadeAnim.target = incoming;
        fadeAnim.duration = root.configuredFadeDuration;
        fadeAnim.restart();
    }

    function applyConfiguredImage() {
        const nextUrl = root.normalizeUrl(root.configuredImage);
        if (!nextUrl) {
            root.loading = false;
            return;
        }
        if (nextUrl === root.displayedUrl && root.pendingSlot === -1) {
            root.loading = false;
            return;
        }
        if (nextUrl === root.pendingUrl && root.pendingSlot !== -1) {
            return;
        }

        // First image load on startup: show directly without fading from blank
        if (!root.displayedUrl) {
            const first = root.slotItem(0);
            root.activeSlot = 0;
            root.pendingSlot = -1;
            root.pendingUrl = "";
            root.displayedUrl = nextUrl;
            first.z = 1;
            first.opacity = 1.0;
            first.source = nextUrl;
            console.info("io.aura.fade: initial ->", nextUrl);
            if (first.status !== Image.Loading) {
                root.loading = false;
            }
            return;
        }

        root.finishPendingImmediately();

        const nextSlot = 1 - root.activeSlot;
        const incoming = root.slotItem(nextSlot);
        root.pendingSlot = nextSlot;
        root.pendingUrl = nextUrl;
        incoming.opacity = 0.0;
        incoming.z = 2;
        incoming.source = "";
        incoming.source = nextUrl;
        root.startCrossfadeIfReady(nextSlot);
    }

    Component.onCompleted: {
        root.loading = true;
        root.applyConfiguredImage();
    }

    Rectangle {
        anchors.fill: parent
        color: root.configuration.Color || "#141618"
    }

    Image {
        id: slot0
        anchors.fill: parent
        asynchronous: true
        cache: false
        autoTransform: true
        smooth: true
        mipmap: true
        fillMode: root.qtFillMode()
        sourceSize: Qt.size(
            Math.max(1, Math.round((root.width > 0 ? root.width : Screen.width) * Screen.devicePixelRatio)),
            Math.max(1, Math.round((root.height > 0 ? root.height : Screen.height) * Screen.devicePixelRatio))
        )
        opacity: 0.0
        z: 0
        onStatusChanged: {
            if (root.pendingSlot === 0) {
                root.startCrossfadeIfReady(0);
            } else if (root.activeSlot === 0 && status !== Image.Loading) {
                root.loading = false;
                if (status === Image.Error) {
                    console.warn("io.aura.fade initial load error:", source);
                }
            }
        }
    }

    Image {
        id: slot1
        anchors.fill: parent
        asynchronous: true
        cache: false
        autoTransform: true
        smooth: true
        mipmap: true
        fillMode: root.qtFillMode()
        sourceSize: Qt.size(
            Math.max(1, Math.round((root.width > 0 ? root.width : Screen.width) * Screen.devicePixelRatio)),
            Math.max(1, Math.round((root.height > 0 ? root.height : Screen.height) * Screen.devicePixelRatio))
        )
        opacity: 0.0
        z: 0
        onStatusChanged: {
            if (root.pendingSlot === 1) {
                root.startCrossfadeIfReady(1);
            } else if (root.activeSlot === 1 && status !== Image.Loading) {
                root.loading = false;
                if (status === Image.Error) {
                    console.warn("io.aura.fade initial load error:", source);
                }
            }
        }
    }

    NumberAnimation {
        id: fadeAnim
        property: "opacity"
        from: 0.0
        to: 1.0
        duration: 1800
        easing.type: Easing.InOutCubic
        onFinished: {
            if (root.pendingSlot >= 0) {
                const finishedSlot = root.pendingSlot;
                const finishedUrl = root.pendingUrl;
                const incoming = root.slotItem(finishedSlot);
                const outgoing = root.slotItem(root.activeSlot);
                incoming.z = 1;
                incoming.opacity = 1.0;
                outgoing.opacity = 0.0;
                outgoing.z = 0;
                outgoing.source = "";
                root.activeSlot = finishedSlot;
                root.displayedUrl = finishedUrl;
                root.pendingSlot = -1;
                root.pendingUrl = "";
                console.info("io.aura.fade: crossfade done ->", finishedUrl);
            }
        }
    }
}

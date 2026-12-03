import QtQuick
import org.kde.plasma.configuration

ConfigModel {
    ConfigCategory {
        name: "General"
        icon: "preferences-desktop-wallpaper"
        source: "configGeneral.qml"
    }
    ConfigCategory {
        name: "API Keys"
        icon: "dialog-password"
        source: "configKeys.qml"
    }
}

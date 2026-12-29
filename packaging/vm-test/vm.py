#!/usr/bin/env python3
"""A throwaway KDE Plasma VM for testing the installer on a machine that has never seen Aura.

    vm.py create        download the Arch cloud image, make the disk and login seed
    vm.py start         boot it (headless; SSH on 127.0.0.1:22422)
    vm.py provision     install Plasma, log in automatically, switch screen locking off,
                        then save that state as "clean-plasma"
    vm.py reset         go back to "clean-plasma" (a running desktop with no Aura)
    vm.py push          copy this checkout to ~/aura-theme-generator in the VM
    vm.py ssh [cmd...]  run a command (or open a shell) as the test user
    vm.py shot OUT.png  screenshot the VM's screen
    vm.py click X Y     left-click at a screen position (1280x800)
    vm.py key NAME      press a key (esc, ret, shift ...)
    vm.py stop          shut it down

Files live in $AURA_VM_DIR (default ~/.cache/aura-vm-test, about 8 GB once provisioned).
Needs qemu-system-x86_64 with KVM, qemu-img, xorriso and ssh. Nothing here needs root on the host.

A typical run:
    vm.py create && vm.py start && vm.py provision
    vm.py push && vm.py ssh 'cd ~/aura-theme-generator && ./install.sh'
    vm.py ssh 'sudo loginctl unlock-sessions'      # Aura waits while the screen is locked
    sleep 120; vm.py shot after-install.png
    vm.py ssh '~/.local/bin/aura-theme-generator uninstall --purge'; vm.py shot after-uninstall.png
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

VM_DIR = Path(os.environ.get("AURA_VM_DIR") or Path.home() / ".cache" / "aura-vm-test")
IMAGE_URL = "https://geo.mirror.pkgbuild.com/images/latest/Arch-Linux-x86_64-cloudimg.qcow2"
SSH_PORT = 22422
SCREEN = (1280, 800)
SNAPSHOT = "clean-plasma"
REPO_ROOT = Path(__file__).resolve().parents[2]
PACKAGES = (
    "plasma-desktop sddm qt6-tools konsole kwallet pipewire wireplumber noto-fonts "
    "xdg-desktop-portal-kde uv git python base-devel python-build python-installer python-hatchling"
)
SESSION_ENV = "export XDG_RUNTIME_DIR=/run/user/1000 DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus; "


def ssh_argv(*command: str) -> list[str]:
    return [
        "ssh", "-q", "-F", "/dev/null", "-i", str(VM_DIR / "vmkey"), "-p", str(SSH_PORT),
        "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null", "-o", "ConnectTimeout=8", "tester@127.0.0.1", *command,
    ]


def ssh(command: str, check: bool = True) -> int:
    result = subprocess.run(ssh_argv(command), check=False)
    if check and result.returncode != 0:
        raise SystemExit(f"command failed in the VM ({result.returncode}): {command[:80]}")
    return result.returncode


def wait_for_ssh(timeout: float = 240.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if subprocess.run(ssh_argv("true"), check=False).returncode == 0:
            return
        time.sleep(4)
    raise SystemExit("the VM did not answer over SSH")


class Monitor:
    """QEMU's control socket (QMP)."""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(600)
        try:
            self.sock.connect(str(VM_DIR / "qmp.sock"))
        except OSError:
            raise SystemExit("the VM is not running (vm.py start)")
        self.stream = self.sock.makefile("rw")
        self.stream.readline()
        self.command("qmp_capabilities")

    def command(self, name: str, **arguments: object) -> dict:
        self.stream.write(json.dumps({"execute": name, "arguments": arguments}) + "\n")
        self.stream.flush()
        while True:
            reply = json.loads(self.stream.readline())
            if "return" in reply or "error" in reply:
                return reply

    def human(self, line: str) -> str:
        return str(self.command("human-monitor-command", **{"command-line": line}).get("return", ""))


def create() -> None:
    VM_DIR.mkdir(parents=True, exist_ok=True)
    base = VM_DIR / "arch-base.qcow2"
    if not base.exists():
        print(f"downloading {IMAGE_URL}")
        expected = urllib.request.urlopen(IMAGE_URL + ".SHA256").read().decode().split()[0]
        urllib.request.urlretrieve(IMAGE_URL, base)
        digest = hashlib.sha256(base.read_bytes()).hexdigest()
        if digest != expected:
            base.unlink()
            raise SystemExit("the downloaded image does not match its published checksum")
    if not (VM_DIR / "vmkey").exists():
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-f", str(VM_DIR / "vmkey"), "-N", "", "-C", "aura-vm-test"],
            check=True,
        )
    public_key = (VM_DIR / "vmkey.pub").read_text().strip()
    (VM_DIR / "user-data").write_text(
        "#cloud-config\nhostname: aura-test\nusers:\n  - name: tester\n    gecos: Test User\n"
        "    groups: [wheel]\n    sudo: \"ALL=(ALL) NOPASSWD:ALL\"\n    shell: /bin/bash\n"
        "    lock_passwd: false\n    plain_text_passwd: tester\n    ssh_authorized_keys:\n"
        f"      - {public_key}\nssh_pwauth: false\n"
    )
    (VM_DIR / "meta-data").write_text("instance-id: aura-test-1\nlocal-hostname: aura-test\n")
    subprocess.run(
        ["xorriso", "-as", "mkisofs", "-output", "seed.iso", "-volid", "CIDATA", "-joliet", "-rock",
         "user-data", "meta-data"],
        cwd=VM_DIR, check=True, capture_output=True,
    )
    # Creating over an existing disk starts again from the bare image.
    subprocess.run(
        ["qemu-img", "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", "arch-base.qcow2", "disk.qcow2", "24G"],
        cwd=VM_DIR, check=True,
    )
    print(f"ready in {VM_DIR}")


def start() -> None:
    subprocess.run(
        [
            "qemu-system-x86_64", "-name", "aura-test", "-enable-kvm", "-cpu", "host", "-smp", "6",
            "-m", "6144",
            "-drive", "file=disk.qcow2,if=virtio,format=qcow2",
            "-drive", "file=seed.iso,media=cdrom,readonly=on",
            "-netdev", f"user,id=n0,hostfwd=tcp:127.0.0.1:{SSH_PORT}-:22",
            "-device", "virtio-net-pci,netdev=n0",
            "-device", "virtio-vga", "-display", "none",
            "-device", "virtio-rng-pci", "-device", "qemu-xhci", "-device", "usb-tablet",
            "-device", "usb-kbd",
            "-qmp", f"unix:{VM_DIR / 'qmp.sock'},server=on,wait=off",
            "-serial", f"file:{VM_DIR / 'serial.log'}", "-daemonize", "-pidfile", str(VM_DIR / "vm.pid"),
        ],
        cwd=VM_DIR, check=True,
    )
    wait_for_ssh()
    ssh("cloud-init status --wait >/dev/null 2>&1; sudo hwclock --hctosys", check=False)
    print("the VM is up")


def provision() -> None:
    ssh(f"sudo pacman -Syu --noconfirm --needed {PACKAGES} >/dev/null")
    ssh(
        "sudo mkdir -p /etc/sddm.conf.d && "
        "printf '[Autologin]\\nUser=tester\\nSession=plasma\\n' | sudo tee /etc/sddm.conf.d/autologin.conf >/dev/null && "
        "sudo systemctl enable sddm >/dev/null 2>&1"
    )
    ssh("sudo systemctl reboot", check=False)
    time.sleep(30)
    wait_for_ssh()
    time.sleep(20)  # the desktop finishes starting
    # A desktop that locks or blanks while a test waits looks like a broken install.
    ssh(
        SESSION_ENV
        + "kwriteconfig6 --file powerdevilrc --group AC --group Display --key TurnOffDisplayWhenIdle false; "
        "kwriteconfig6 --file powerdevilrc --group AC --group Display --key DimDisplayWhenIdle false; "
        "kwriteconfig6 --file powerdevilrc --group AC --group SuspendAndShutdown --key AutoSuspendAction 0; "
        "kwriteconfig6 --file kscreenlockerrc --group Daemon --key Autolock false; "
        "kwriteconfig6 --file kscreenlockerrc --group Daemon --key LockOnResume false; "
        "systemctl --user restart plasma-powerdevil.service; sync"
    )
    Monitor().human(f"savevm {SNAPSHOT}")
    print(f"provisioned; saved as {SNAPSHOT}")


def reset() -> None:
    monitor = Monitor()
    monitor.human(f"loadvm {SNAPSHOT}")
    time.sleep(2)
    # The saved desktop may be locked with its screen off, and Aura holds wallpaper changes
    # (rechecking every two minutes) while it is: wake it and unlock it first.
    monitor.human("sendkey shift")
    ssh("sudo hwclock --hctosys; sudo loginctl unlock-sessions", check=False)
    time.sleep(3)
    print(f"back at {SNAPSHOT}")


def push() -> None:
    archive = subprocess.Popen(
        ["git", "-C", str(REPO_ROOT), "archive", "--prefix=aura-theme-generator/", "HEAD"],
        stdout=subprocess.PIPE,
    )
    subprocess.run(
        ssh_argv("rm -rf ~/aura-theme-generator && tar -x -C ~ 2>/dev/null"),
        stdin=archive.stdout, check=True,
    )
    archive.wait()
    print("copied HEAD to ~/aura-theme-generator in the VM")


def shot(out: str) -> None:
    reply = Monitor().command("screendump", filename=str(Path(out).resolve()), format="png")
    if "error" in reply:
        raise SystemExit(reply["error"])
    time.sleep(0.5)


def click(x: int, y: int) -> None:
    monitor = Monitor()
    position = [
        {"type": "abs", "data": {"axis": "x", "value": int(x * 32767 / SCREEN[0])}},
        {"type": "abs", "data": {"axis": "y", "value": int(y * 32767 / SCREEN[1])}},
    ]
    monitor.command("input-send-event", events=position)
    time.sleep(0.3)
    for down in (True, False):
        monitor.command("input-send-event", events=[{"type": "btn", "data": {"down": down, "button": "left"}}])
        time.sleep(0.1)


def stop() -> None:
    ssh("sudo poweroff", check=False)
    print("shutting down")


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    action, rest = argv[0], argv[1:]
    if action == "ssh":
        return subprocess.run(ssh_argv(*rest), check=False).returncode
    if action == "shot" and len(rest) == 1:
        shot(rest[0])
    elif action == "click" and len(rest) == 2:
        click(int(rest[0]), int(rest[1]))
    elif action == "key" and len(rest) == 1:
        Monitor().human(f"sendkey {rest[0]}")
    elif action in ("create", "start", "provision", "reset", "push", "stop") and not rest:
        {"create": create, "start": start, "provision": provision, "reset": reset, "push": push, "stop": stop}[action]()
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

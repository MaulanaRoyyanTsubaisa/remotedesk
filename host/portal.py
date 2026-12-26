"""Minta izin rekam layar lewat xdg-desktop-portal (Wayland: Hyprland, GNOME, KDE).

Hasilnya: file descriptor PipeWire + node id, dipakai oleh `pipewiresrc`.
Token restore disimpan supaya run berikutnya tidak perlu klik pilih layar lagi.
"""
import os
import random
import string

from gi.repository import Gio, GLib

BUS = "org.freedesktop.portal.Desktop"
PATH = "/org/freedesktop/portal/desktop"
IFACE = "org.freedesktop.portal.ScreenCast"
REQ_IFACE = "org.freedesktop.portal.Request"

SOURCE_MONITOR = 1
CURSOR_EMBEDDED = 2
PERSIST_UNTIL_REVOKED = 2


class PortalError(RuntimeError):
    pass


def _token(prefix="rd"):
    return prefix + "".join(random.choices(string.ascii_lowercase + string.digits, k=10))


class ScreenCastSession:
    def __init__(self, token_file):
        self.token_file = token_file
        self.conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.sender = self.conn.get_unique_name()[1:].replace(".", "_")
        self.session_handle = None
        self.node_id = None
        self.fd = None
        self.size = None

    # ---- helper: panggil method portal lalu tunggu sinyal Response ----
    def _request(self, method, args_builder, timeout_s=120):
        handle_token = _token()
        req_path = f"/org/freedesktop/portal/desktop/request/{self.sender}/{handle_token}"
        loop = GLib.MainLoop()
        result = {}

        def on_response(_conn, _sender, _path, _iface, _signal, params):
            code, results = params.unpack()
            result["code"] = code
            result["results"] = results
            loop.quit()

        sub = self.conn.signal_subscribe(BUS, REQ_IFACE, "Response", req_path, None,
                                         Gio.DBusSignalFlags.NO_MATCH_RULE, on_response)
        try:
            self.conn.call_sync(BUS, PATH, IFACE, method, args_builder(handle_token),
                                None, Gio.DBusCallFlags.NONE, -1, None)
            timer = GLib.timeout_add_seconds(timeout_s, lambda: (result.setdefault("code", -1), loop.quit(), True)[2])
            loop.run()
            GLib.source_remove(timer)
        finally:
            self.conn.signal_unsubscribe(sub)
        if result.get("code") != 0:
            raise PortalError(f"Portal {method} gagal/ditolak (kode {result.get('code')})")
        return result["results"]

    def _load_token(self):
        try:
            with open(self.token_file) as f:
                return f.read().strip() or None
        except FileNotFoundError:
            return None

    def _save_token(self, tok):
        os.makedirs(os.path.dirname(self.token_file), exist_ok=True)
        with open(self.token_file, "w") as f:
            f.write(tok)

    def start(self):
        res = self._request("CreateSession", lambda ht: GLib.Variant("(a{sv})", ({
            "handle_token": GLib.Variant("s", ht),
            "session_handle_token": GLib.Variant("s", _token("rds")),
        },)))
        self.session_handle = res["session_handle"]

        opts = {
            "handle_token": None,  # diisi di builder
            "types": GLib.Variant("u", SOURCE_MONITOR),
            "multiple": GLib.Variant("b", False),
            "cursor_mode": GLib.Variant("u", CURSOR_EMBEDDED),
            "persist_mode": GLib.Variant("u", PERSIST_UNTIL_REVOKED),
        }
        restore = self._load_token()
        if restore:
            opts["restore_token"] = GLib.Variant("s", restore)

        def sel_builder(ht):
            o = dict(opts)
            o["handle_token"] = GLib.Variant("s", ht)
            return GLib.Variant("(oa{sv})", (self.session_handle, o))

        self._request("SelectSources", sel_builder)

        res = self._request("Start", lambda ht: GLib.Variant("(osa{sv})", (
            self.session_handle, "", {"handle_token": GLib.Variant("s", ht)})))
        streams = res.get("streams") or []
        if not streams:
            raise PortalError("Portal tidak mengembalikan stream layar")
        node_id, props = streams[0]
        self.node_id = node_id
        self.size = tuple(props.get("size", (0, 0)))
        self.position = tuple(props.get("position", (0, 0)))
        if res.get("restore_token"):
            self._save_token(res["restore_token"])

        ret, fd_list = self.conn.call_with_unix_fd_list_sync(
            BUS, PATH, IFACE, "OpenPipeWireRemote",
            GLib.Variant("(oa{sv})", (self.session_handle, {})),
            GLib.VariantType("(h)"), Gio.DBusCallFlags.NONE, -1, None, None)
        self.fd = fd_list.get(ret.unpack()[0])
        return self

    def close(self):
        if self.session_handle:
            try:
                self.conn.call_sync(BUS, self.session_handle, "org.freedesktop.portal.Session",
                                    "Close", None, None, Gio.DBusCallFlags.NONE, -1, None)
            except GLib.Error:
                pass
            self.session_handle = None
        if self.fd is not None:   # pipeline memegang salinannya sendiri
            os.close(self.fd)
            self.fd = None

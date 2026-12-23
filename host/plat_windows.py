"""Backend Windows 10/11. Bisa jalan biasa (tanpa admin) atau sebagai worker service SYSTEM
("mode penuh", lihat win_service.py): layar kunci, UAC, aplikasi admin, Ctrl+Alt+Del.

- Layar  : Desktop Duplication (ffmpeg `ddagrab`, tetap di GPU) -> H.264 di GPU
           (AMD AMF / NVIDIA NVENC / Intel QSV / Media Foundation, cadangan x264)
- Suara  : WASAPI loopback (suara yang sedang diputar) -> Opus (ffmpeg)
- Input  : SendInput (scancode, jadi tombol Windows, Alt+Tab, dll. ikut)
- Clipboard, cegah sleep: Win32 API lewat ctypes

Antarmukanya sama dengan plat_linux.py.
"""
import asyncio
import ctypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from ctypes import wintypes as W
from pathlib import Path

NAME = "windows"

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

CREATE_NO_WINDOW = 0x08000000


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


# Koordinat dalam piksel fisik (bukan yang diskalakan DPI), supaya cocok dengan DXGI & SendInput.
try:
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
except Exception:
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
    except Exception:
        pass


SERVICE_NAME = "RemoteDeskHost"
DATA_DIR = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "RemoteDesk"
EV_SAS, EV_LOCK, EV_RELOAD = "Global\\RemoteDeskSAS", "Global\\RemoteDeskLock", "Global\\RemoteDeskReload"
SERVICE_MODE = False   # True di dalam worker service (SYSTEM)


def service_installed():
    import winreg
    try:
        winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, "SYSTEM\\CurrentControlSet\\Services\\" + SERVICE_NAME).Close()
        return True
    except OSError:
        return False


def user_config_dir():
    return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "RemoteDesk"


def config_dir():
    if os.environ.get("REMOTEDESK_CONF"):
        return Path(os.environ["REMOTEDESK_CONF"])
    return DATA_DIR if service_installed() else user_config_dir()


def home_dir():
    """Folder home pengguna yang sedang login (worker service jalan sebagai SYSTEM)."""
    return Path(os.environ.get("REMOTEDESK_HOME") or Path.home())


def app_dirs():
    """Folder tempat mencari ffmpeg.exe / cloudflared.exe (di samping exe dulu)."""
    dirs = []
    if getattr(sys, "frozen", False):
        dirs.append(Path(sys.executable).resolve().parent)
        if hasattr(sys, "_MEIPASS"):
            dirs.append(Path(sys._MEIPASS))
    here = Path(__file__).resolve().parent
    dirs += [here, here / "bin"]
    return dirs


def find_tool(name):
    for d in app_dirs():
        for cand in (d / name, d / "bin" / name):
            if cand.is_file():
                return str(cand)
    return shutil.which(name)


def cloudflared_exe():
    return find_tool("cloudflared.exe") or find_tool("cloudflared-windows-amd64.exe")


def ffmpeg_exe():
    exe = find_tool("ffmpeg.exe")
    if not exe:
        raise RuntimeError("ffmpeg.exe tidak ditemukan (taruh di folder yang sama dengan RemoteDesk-Host.exe)")
    return exe


# =====================================================================
# Monitor: DXGI (urutan adapter/output untuk ddagrab) + DisplayConfig (nama merek)
# =====================================================================
class GUID(ctypes.Structure):
    _fields_ = [("a", ctypes.c_uint32), ("b", ctypes.c_uint16), ("c", ctypes.c_uint16),
                ("d", ctypes.c_ubyte * 8)]


def _guid(a, b, c, d):
    g = GUID(a, b, c)
    for i, x in enumerate(d):
        g.d[i] = x
    return g


IID_IDXGIFactory1 = _guid(0x770aae78, 0xf26f, 0x4dba, [0xa8, 0x29, 0x25, 0x3c, 0x83, 0xd1, 0xb3, 0x87])


class LUID(ctypes.Structure):
    _fields_ = [("LowPart", W.DWORD), ("HighPart", W.LONG)]


class DXGI_OUTPUT_DESC(ctypes.Structure):
    _fields_ = [("DeviceName", W.WCHAR * 32), ("DesktopCoordinates", W.RECT),
                ("AttachedToDesktop", W.BOOL), ("Rotation", ctypes.c_int), ("Monitor", W.HMONITOR)]


class DXGI_ADAPTER_DESC1(ctypes.Structure):
    _fields_ = [("Description", W.WCHAR * 128), ("VendorId", W.UINT), ("DeviceId", W.UINT),
                ("SubSysId", W.UINT), ("Revision", W.UINT), ("DedicatedVideoMemory", ctypes.c_size_t),
                ("DedicatedSystemMemory", ctypes.c_size_t), ("SharedSystemMemory", ctypes.c_size_t),
                ("AdapterLuid", LUID), ("Flags", W.UINT)]


def _vcall(obj, idx, *args, argtypes=()):
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)(vtbl[idx])
    return fn(obj, *args)


def _release(obj):
    if obj:
        vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])(obj)


def dxgi_outputs():
    """[{adapter, output, gdi, rect, vendor, gpu}] untuk semua monitor aktif."""
    out = []
    dxgi = ctypes.WinDLL("dxgi")
    factory = ctypes.c_void_p()
    if dxgi.CreateDXGIFactory1(ctypes.byref(IID_IDXGIFactory1), ctypes.byref(factory)) != 0:
        return out
    try:
        ai = 0
        while True:
            adapter = ctypes.c_void_p()
            if _vcall(factory, 12, ai, ctypes.byref(adapter), argtypes=(W.UINT, ctypes.c_void_p)) != 0:
                break  # EnumAdapters1 -> DXGI_ERROR_NOT_FOUND
            ad = DXGI_ADAPTER_DESC1()
            _vcall(adapter, 10, ctypes.byref(ad), argtypes=(ctypes.c_void_p,))  # GetDesc1
            oi = 0
            while True:
                output = ctypes.c_void_p()
                if _vcall(adapter, 7, oi, ctypes.byref(output), argtypes=(W.UINT, ctypes.c_void_p)) != 0:
                    break
                od = DXGI_OUTPUT_DESC()
                _vcall(output, 7, ctypes.byref(od), argtypes=(ctypes.c_void_p,))
                _release(output)
                r = od.DesktopCoordinates
                if od.AttachedToDesktop:
                    out.append({"adapter": ai, "output": oi, "gdi": od.DeviceName,
                                "rect": (r.left, r.top, r.right - r.left, r.bottom - r.top),
                                "vendor": ad.VendorId, "gpu": ad.Description})
                oi += 1
            _release(adapter)
            ai += 1
    finally:
        _release(factory)
    return out


class DC_PATH_SOURCE(ctypes.Structure):
    _fields_ = [("adapterId", LUID), ("id", ctypes.c_uint32), ("modeInfoIdx", ctypes.c_uint32),
                ("statusFlags", ctypes.c_uint32)]


class DC_PATH_TARGET(ctypes.Structure):
    _fields_ = [("adapterId", LUID), ("id", ctypes.c_uint32), ("modeInfoIdx", ctypes.c_uint32),
                ("outputTechnology", ctypes.c_uint32), ("rotation", ctypes.c_uint32),
                ("scaling", ctypes.c_uint32), ("refreshNum", ctypes.c_uint32), ("refreshDen", ctypes.c_uint32),
                ("scanLineOrdering", ctypes.c_uint32), ("targetAvailable", W.BOOL),
                ("statusFlags", ctypes.c_uint32)]


class DC_PATH_INFO(ctypes.Structure):
    _fields_ = [("sourceInfo", DC_PATH_SOURCE), ("targetInfo", DC_PATH_TARGET), ("flags", ctypes.c_uint32)]


class DC_MODE_INFO(ctypes.Structure):
    _fields_ = [("infoType", ctypes.c_uint32), ("id", ctypes.c_uint32), ("adapterId", LUID),
                ("u", ctypes.c_ubyte * 48)]


class DC_HEADER(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32), ("size", ctypes.c_uint32), ("adapterId", LUID),
                ("id", ctypes.c_uint32)]


class DC_SOURCE_NAME(ctypes.Structure):
    _fields_ = [("header", DC_HEADER), ("viewGdiDeviceName", W.WCHAR * 32)]


class DC_TARGET_NAME(ctypes.Structure):
    _fields_ = [("header", DC_HEADER), ("flags", ctypes.c_uint32), ("outputTechnology", ctypes.c_uint32),
                ("edidManufactureId", ctypes.c_uint16), ("edidProductCodeId", ctypes.c_uint16),
                ("connectorInstance", ctypes.c_uint32), ("monitorFriendlyDeviceName", W.WCHAR * 64),
                ("monitorDevicePath", W.WCHAR * 128)]


# Kode pabrikan EDID (PNP ID) -> merek, supaya config "Xiaomi" tetap cocok di Windows
PNP_BRANDS = {
    "XMI": "Xiaomi", "SAM": "Samsung", "SEC": "Samsung", "DEL": "Dell", "GSM": "LG", "LGD": "LG",
    "AUS": "ASUS", "ACI": "ASUS", "ACR": "Acer", "AOC": "AOC", "BNQ": "BenQ", "HWP": "HP", "HPN": "HP",
    "LEN": "Lenovo", "MSI": "MSI", "PHL": "Philips", "VSC": "ViewSonic", "SNY": "Sony", "BOE": "BOE",
    "AUO": "AUO", "CMN": "Innolux", "SHP": "Sharp", "IVM": "iiyama", "GBT": "Gigabyte", "HKC": "HKC",
    "KOS": "KOORUI", "MAX": "Maxdata", "NEC": "NEC", "EIZ": "EIZO", "ENC": "EIZO", "TCL": "TCL",
    "HSD": "HannStar", "HIQ": "Hyundai", "RTK": "Realtek", "SKG": "Skyworth", "HUW": "Huawei",
    "MEI": "Panasonic", "TSB": "Toshiba", "APP": "Apple", "GGL": "Google", "VIZ": "Vizio",
}


def _pnp(v):
    v = ((v & 0xFF) << 8) | (v >> 8)
    return "".join(chr(((v >> s) & 31) + 64) for s in (10, 5, 0))


def display_names():
    """{'\\\\.\\DISPLAY1': {'friendly': 'Mi Monitor', 'pnp': 'XMI'}}"""
    res = {}
    try:
        np_, nm = ctypes.c_uint32(), ctypes.c_uint32()
        QDC_ONLY_ACTIVE_PATHS = 2
        if user32.GetDisplayConfigBufferSizes(QDC_ONLY_ACTIVE_PATHS, ctypes.byref(np_), ctypes.byref(nm)) != 0:
            return res
        paths = (DC_PATH_INFO * np_.value)()
        modes = (DC_MODE_INFO * nm.value)()
        if user32.QueryDisplayConfig(QDC_ONLY_ACTIVE_PATHS, ctypes.byref(np_), paths, ctypes.byref(nm),
                                     modes, None) != 0:
            return res
        for p in paths[:np_.value]:
            src = DC_SOURCE_NAME()
            src.header.type, src.header.size = 1, ctypes.sizeof(src)
            src.header.adapterId, src.header.id = p.sourceInfo.adapterId, p.sourceInfo.id
            tgt = DC_TARGET_NAME()
            tgt.header.type, tgt.header.size = 2, ctypes.sizeof(tgt)
            tgt.header.adapterId, tgt.header.id = p.targetInfo.adapterId, p.targetInfo.id
            if user32.DisplayConfigGetDeviceInfo(ctypes.byref(src)) != 0:
                continue
            ok = user32.DisplayConfigGetDeviceInfo(ctypes.byref(tgt)) == 0
            res[src.viewGdiDeviceName] = {
                "friendly": tgt.monitorFriendlyDeviceName if ok else "",
                "pnp": _pnp(tgt.edidManufactureId) if ok and tgt.edidManufactureId else "",
            }
    except Exception as ex:
        log("DisplayConfig gagal:", ex)
    return res


def _monitors_full():
    names = display_names()
    out = []
    for o in dxgi_outputs():
        gdi = o["gdi"]
        short = gdi.replace("\\\\.\\", "").replace("\\", "")
        n = names.get(gdi, {})
        brand = PNP_BRANDS.get(n.get("pnp", ""), n.get("pnp", ""))
        friendly = n.get("friendly", "")
        x, y, w, h = o["rect"]
        if brand and friendly and not friendly.lower().startswith(brand.lower()):
            title = f"{brand} {friendly}"
        else:
            title = friendly or brand or short
        out.append(dict(o, name=short, label=f"{title} ({w}x{h})",
                        desc=f"{short} {gdi} {brand} {friendly} {n.get('pnp', '')}",
                        brand=f"{brand} {friendly}".strip(), w=w, h=h))
    return out


def list_monitors():
    try:
        return [{k: m[k] for k in ("name", "label", "desc", "brand", "w", "h")} for m in _monitors_full()]
    except Exception as ex:
        log("Daftar monitor gagal:", ex)
        return []


def virtual_screen():
    g = user32.GetSystemMetrics
    return (g(76), g(77), g(78), g(79))


# =====================================================================
# Desktop aktif (Default / Winlogon = layar kunci, UAC, Ctrl+Alt+Del) untuk worker service
# =====================================================================
user32.OpenInputDesktop.restype = W.HANDLE
user32.OpenInputDesktop.argtypes = (W.DWORD, W.BOOL, W.DWORD)
user32.GetUserObjectInformationW.argtypes = (W.HANDLE, ctypes.c_int, ctypes.c_void_p, W.DWORD,
                                             ctypes.POINTER(W.DWORD))
user32.SetThreadDesktop.argtypes = (W.HANDLE,)
user32.CloseDesktop.argtypes = (W.HANDLE,)
_desktop = "Default"


def input_desktop_name():
    h = user32.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
    if not h:
        return None
    try:
        buf, n = ctypes.create_unicode_buffer(64), W.DWORD()
        if user32.GetUserObjectInformationW(h, 2, buf, ctypes.sizeof(buf), ctypes.byref(n)):  # UOI_NAME
            return buf.value
        return None
    finally:
        user32.CloseDesktop(h)


def current_desktop():
    return _desktop


def watch_desktop(callback):
    """Panggil callback(nama) setiap desktop input berganti (hanya mode service)."""
    global _desktop
    if not SERVICE_MODE:
        return
    _desktop = input_desktop_name() or "Default"

    def run():
        global _desktop
        while True:
            time.sleep(0.2)
            name = input_desktop_name()
            if name and name != _desktop:
                _desktop = name
                callback(name)
    threading.Thread(target=run, daemon=True).start()


def caps():
    """Kemampuan tambahan yang ditampilkan klien sebagai tombol."""
    return ["lock", "sas"] if SERVICE_MODE else ["lock"]


def _signal(name):
    h = kernel32.OpenEventW(0x0002, False, name)
    if not h:
        return False
    kernel32.SetEvent(h)
    kernel32.CloseHandle(h)
    return True


def lock_screen():
    if SERVICE_MODE:
        return _signal(EV_LOCK)
    return bool(user32.LockWorkStation())


def send_sas():
    if not SERVICE_MODE:
        log("Ctrl+Alt+Del butuh mode penuh (service)")
        return False
    return _signal(EV_SAS)


class _SA(ctypes.Structure):
    _fields_ = [("nLength", W.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p), ("bInheritHandle", W.BOOL)]


class _SI(ctypes.Structure):
    _fields_ = [("cb", W.DWORD), ("lpReserved", W.LPWSTR), ("lpDesktop", W.LPWSTR), ("lpTitle", W.LPWSTR),
                ("dwX", W.DWORD), ("dwY", W.DWORD), ("dwXSize", W.DWORD), ("dwYSize", W.DWORD),
                ("dwXCountChars", W.DWORD), ("dwYCountChars", W.DWORD), ("dwFillAttribute", W.DWORD),
                ("dwFlags", W.DWORD), ("wShowWindow", W.WORD), ("cbReserved2", W.WORD),
                ("lpReserved2", ctypes.c_void_p), ("hStdInput", W.HANDLE), ("hStdOutput", W.HANDLE),
                ("hStdError", W.HANDLE)]


class _SIEX(ctypes.Structure):
    _fields_ = [("StartupInfo", _SI), ("lpAttributeList", ctypes.c_void_p)]


class _PI(ctypes.Structure):
    _fields_ = [("hProcess", W.HANDLE), ("hThread", W.HANDLE), ("dwProcessId", W.DWORD), ("dwThreadId", W.DWORD)]


kernel32.CreatePipe.argtypes = (ctypes.POINTER(W.HANDLE), ctypes.POINTER(W.HANDLE), ctypes.c_void_p, W.DWORD)
kernel32.SetHandleInformation.argtypes = (W.HANDLE, W.DWORD, W.DWORD)
kernel32.CreateFileW.restype = W.HANDLE
kernel32.CreateFileW.argtypes = (W.LPCWSTR, W.DWORD, W.DWORD, ctypes.c_void_p, W.DWORD, W.DWORD, W.HANDLE)
kernel32.InitializeProcThreadAttributeList.argtypes = (ctypes.c_void_p, W.DWORD, W.DWORD,
                                                       ctypes.POINTER(ctypes.c_size_t))
kernel32.UpdateProcThreadAttribute.argtypes = (ctypes.c_void_p, W.DWORD, ctypes.c_size_t, ctypes.c_void_p,
                                               ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p)
kernel32.DeleteProcThreadAttributeList.argtypes = (ctypes.c_void_p,)
kernel32.CreateProcessW.argtypes = (W.LPCWSTR, W.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, W.BOOL, W.DWORD,
                                    ctypes.c_void_p, W.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p)
kernel32.GetExitCodeProcess.argtypes = (W.HANDLE, ctypes.POINTER(W.DWORD))
kernel32.TerminateProcess.argtypes = (W.HANDLE, W.UINT)
kernel32.CloseHandle.argtypes = (W.HANDLE,)


class DeskProc:
    """Seperti subprocess.Popen (pipe stdout/stderr, stdin opsional) tapi di desktop tertentu,
    mis. "winsta0\\Winlogon" supaya ffmpeg bisa merekam layar kunci / UAC."""

    def __init__(self, cmd, desktop, stdin=False):
        import msvcrt
        sa = _SA(ctypes.sizeof(_SA), None, True)

        def pipe(parent_reads):
            r, w = W.HANDLE(), W.HANDLE()
            if not kernel32.CreatePipe(ctypes.byref(r), ctypes.byref(w), ctypes.byref(sa), 1 << 20):
                raise ctypes.WinError(ctypes.get_last_error())
            mine, theirs = (r, w) if parent_reads else (w, r)
            kernel32.SetHandleInformation(mine, 1, 0)  # ujung milik kita tidak diwariskan
            return mine.value, theirs.value

        out_r, out_w = pipe(True)
        err_r, err_w = pipe(True)
        if stdin:
            in_w, in_r = pipe(False)
        else:
            in_w = None
            in_r = kernel32.CreateFileW("NUL", 0x80000000, 3, ctypes.byref(sa), 3, 0, None)
        handles = (W.HANDLE * 3)(in_r, out_w, err_w)
        size = ctypes.c_size_t()
        kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
        attr = ctypes.create_string_buffer(size.value)
        kernel32.InitializeProcThreadAttributeList(attr, 1, 0, ctypes.byref(size))
        kernel32.UpdateProcThreadAttribute(attr, 0, 0x20002, handles, ctypes.sizeof(handles), None, None)
        si = _SIEX()
        si.StartupInfo.cb = ctypes.sizeof(_SIEX)
        si.StartupInfo.lpDesktop = desktop
        si.StartupInfo.dwFlags = 0x100  # STARTF_USESTDHANDLES
        si.StartupInfo.hStdInput, si.StartupInfo.hStdOutput, si.StartupInfo.hStdError = in_r, out_w, err_w
        si.lpAttributeList = ctypes.cast(attr, ctypes.c_void_p)
        pi = _PI()
        line = ctypes.create_unicode_buffer(subprocess.list2cmdline(cmd))
        ok = kernel32.CreateProcessW(None, line, None, None, True, CREATE_NO_WINDOW | 0x00080000, None, None,
                                     ctypes.byref(si), ctypes.byref(pi))
        err = ctypes.get_last_error()
        kernel32.DeleteProcThreadAttributeList(attr)
        for hnd in (in_r, out_w, err_w):
            kernel32.CloseHandle(hnd)
        if not ok:
            for hnd in (out_r, err_r, in_w):
                if hnd:
                    kernel32.CloseHandle(hnd)
            raise ctypes.WinError(err)
        kernel32.CloseHandle(pi.hThread)
        self._h, self.pid = pi.hProcess, pi.dwProcessId
        self.stdout = open(msvcrt.open_osfhandle(out_r, os.O_RDONLY), "rb", buffering=0)
        self.stderr = open(msvcrt.open_osfhandle(err_r, os.O_RDONLY), "rb", buffering=0)
        self.stdin = open(msvcrt.open_osfhandle(in_w, 0), "wb", buffering=0) if stdin else None
        self.returncode = None

    def poll(self):
        if self.returncode is None and self._h:
            code = W.DWORD()
            kernel32.GetExitCodeProcess(self._h, ctypes.byref(code))
            if code.value != 259:
                self.returncode = code.value
        return self.returncode

    def wait(self, timeout=None):
        ms = 0xFFFFFFFF if timeout is None else int(timeout * 1000)
        if kernel32.WaitForSingleObject(self._h, ms) == 0x102:
            raise subprocess.TimeoutExpired("ffmpeg", timeout)
        return self.poll()

    def kill(self):
        if self.poll() is None:
            kernel32.TerminateProcess(self._h, 1)

    def __del__(self):
        try:
            if self._h:
                kernel32.CloseHandle(self._h)
                self._h = None
        except Exception:
            pass


def _ff_popen(cmd):
    if SERVICE_MODE:
        return DeskProc(cmd, "winsta0\\" + _desktop)
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                            bufsize=0, creationflags=CREATE_NO_WINDOW)


def _flv_frames(f):
    """Baca FLV dari ffmpeg, hasilkan (frame Annex-B, keyframe?, jenis NAL). Berhenti dengan EOFError di ujung."""
    sps_pps = b""

    def rd(n):
        buf = b""
        while len(buf) < n:
            chunk = f.read(n - len(buf))
            if not chunk:
                raise EOFError
            buf += chunk
        return buf

    hdr = rd(9)
    if hdr[:3] != b"FLV":
        raise EOFError
    rd(int.from_bytes(hdr[5:9], "big") - 9 + 4)
    while True:
        th = rd(11)
        size = int.from_bytes(th[1:4], "big")
        data = rd(size)
        rd(4)
        if th[0] != 9 or size < 5 or (data[0] & 0x0F) != 7:
            continue
        ptype = data[1]
        body = data[5:]
        if ptype == 0:  # AVCDecoderConfigurationRecord
            sps_pps = _avcc_config_to_annexb(body)
            continue
        if ptype != 1:
            continue
        raw, p = [], 0
        if body[:4] == b"\x00\x00\x00\x01" or body[:3] == b"\x00\x00\x01":
            # sebagian encoder (mis. AMF tanpa extradata) membuat FLV berisi Annex-B, bukan AVCC
            raw = [n.rstrip(b"\x00") for n in re.split(b"\x00\x00\x01", body)]
        else:
            while p + 4 <= len(body):
                n = int.from_bytes(body[p:p + 4], "big")
                raw.append(body[p + 4:p + 4 + n])
                p += 4 + n
        nals = [b"\x00\x00\x00\x01" + n for n in raw if n]
        types = {n[4] & 0x1F for n in nals}
        if 7 in types:   # SPS/PPS di dalam aliran: simpan untuk keyframe berikutnya
            sps_pps = b"".join(n for n in nals if n[4] & 0x1F in (7, 8))
        key = (data[0] >> 4) == 1 or 5 in types
        au = b"".join(nals)
        if key and 7 not in types:
            au = sps_pps + au
        if au:
            yield au, key, types


def _has_sps(au):
    return any(n and n[0] & 0x1F == 7 for n in au.split(b"\x00\x00\x01")[1:])


def _decode_check(h264):
    """Decode balik hasil encoder. Kembali (jumlah frame yang terbaca, titik paling terang 0..255)."""
    r = subprocess.run([ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-f", "h264", "-i", "pipe:0",
                        "-fps_mode", "passthrough", "-vf", "scale=32:18", "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1"],
                       input=h264, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10,
                       creationflags=CREATE_NO_WINDOW)
    return len(r.stdout) // (32 * 18), max(r.stdout[-32 * 18:] or b"\0")


def _ff_probe(cmd, timeout=12):
    """Uji encoder dengan jalur yang sama seperti siaran sungguhan (FLV lewat pipe), lalu decode balik hasilnya.
    Kembali (ok, keterangan, hitam?): ok hanya kalau gambarnya benar-benar bisa dibaca."""
    p = _ff_popen(cmd)
    err, aus = [], []

    def read_err():
        try:
            for ln in p.stderr:
                err.append(ln.decode(errors="replace").strip())
        except (OSError, ValueError):
            pass

    def read_out():
        try:
            for au, _key, _types in _flv_frames(p.stdout):
                aus.append(au)
        except (EOFError, OSError, ValueError):
            pass
    ts = [threading.Thread(target=read_out, daemon=True), threading.Thread(target=read_err, daemon=True)]
    for t in ts:
        t.start()
    try:
        p.wait(timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        return False, "timeout", False
    for t in ts:
        t.join(2)
    why = ([e for e in err if e][-1:] or [""])[0]
    if p.returncode != 0 or not aus:
        return False, why or "tidak ada frame yang keluar", False
    if not _has_sps(aus[0]):
        return False, "frame pertama tanpa SPS", False
    try:
        n, peak = _decode_check(b"".join(aus))
    except (OSError, subprocess.SubprocessError) as ex:
        return True, f"tidak bisa dicek: {ex}", False
    if not n:
        return False, f"{len(aus)} frame keluar tapi tidak bisa di-decode", False
    return True, "", peak < 24


# =====================================================================
# Video: ffmpeg ddagrab -> encoder GPU -> FLV (pipe) -> Annex-B per frame
# =====================================================================
_ff_filters = None
_chain_cache = {}   # (adapter, output, w, h, fps, desktop) -> index kandidat yang berhasil
_chain_bad = {}     # kunci yang sama -> {index: waktu}: lolos uji tapi tidak mengirim frame sungguhan
BAD_TTL = 600       # detik: setelah itu kandidat yang dicoret boleh dicoba lagi
FORCE_ENCODER = ""  # dari config "encoder" (amf/nvenc/qsv/mf-hw/mf/x264); kosong = otomatis


def ff_filters():
    global _ff_filters
    if _ff_filters is None:
        try:
            out = subprocess.run([ffmpeg_exe(), "-hide_banner", "-filters"], capture_output=True, text=True,
                                 timeout=10, creationflags=CREATE_NO_WINDOW).stdout
            _ff_filters = {ln.split()[1] for ln in out.splitlines() if len(ln.split()) > 2}
        except Exception:
            _ff_filters = set()
    return _ff_filters


def _enc_args(enc, kbps, fps):
    g = str(fps)  # keyframe tiap 1 detik (klien baru / tertinggal tidak menunggu lama)
    rate = ["-b:v", f"{kbps}k", "-maxrate", f"{kbps}k", "-bufsize", f"{max(kbps // 2, 500)}k", "-g", g, "-bf", "0"]
    if enc == "amf":
        # AMF: SPS/PPS diulang di tiap keyframe, keyframe dipaksa IDR tiap 1 detik, tanpa antrean 16 frame
        return ["-c:v", "h264_amf", "-usage", "ultralowlatency", "-quality", "speed", "-rc", "cbr",
                "-header_spacing", g, "-forced_idr", "1", "-async_depth", "1",
                "-force_key_frames", "expr:gte(t,n_forced*1)"] + rate
    if enc == "nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p1", "-tune", "ull", "-rc", "cbr", "-zerolatency", "1",
                "-delay", "0"] + rate
    if enc == "qsv":
        return ["-c:v", "h264_qsv", "-preset", "veryfast", "-async_depth", "1"] + rate
    if enc == "mf-hw":
        return ["-c:v", "h264_mf", "-hw_encoding", "1", "-rate_control", "cbr", "-scenario", "display_remoting"] + rate
    if enc == "mf":
        return ["-c:v", "h264_mf", "-rate_control", "cbr", "-scenario", "display_remoting"] + rate
    return ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-threads", "4"] + rate


def _candidates(mon, w, h, fps):
    """Daftar (encoder, filter, mode) dari yang paling hemat CPU.
    mode: "dda" (Desktop Duplication, butuh GPU), "qsv" (dda + Intel QSV), "gdi" (cadangan tanpa GPU)."""
    src = f"ddagrab=output_idx={mon['output']}:framerate={fps}:draw_mouse=1:dup_frames=1"
    scale = (w, h) != (mon["w"], mon["h"])
    filters = ff_filters()
    hw = {0x1002: ["amf"], 0x10DE: ["nvenc"], 0x8086: ["qsv"]}.get(mon["vendor"], [])
    hw += [e for e in ("amf", "nvenc", "qsv") if e not in hw]
    cands = []
    cpu = src + ",hwdownload,format=bgra" + (f",scale={w}:{h}:flags=bilinear" if scale else "") + ",format=nv12"
    for enc in hw:
        if enc == "qsv":
            gpu = src + (f",scale_d3d11={w}:{h}:format=nv12" if scale and "scale_d3d11" in filters else "")
            if not scale or "scale_d3d11" in filters:
                cands.append((enc, gpu + ",hwmap=derive_device=qsv,format=qsv", "qsv"))
        else:
            if not scale:
                cands.append((enc, src, "dda"))
            else:
                if "scale_d3d11" in filters:
                    cands.append((enc, src + f",scale_d3d11={w}:{h}", "dda"))
                if enc == "amf" and "vpp_amf" in filters:
                    cands.append((enc, src + f",vpp_amf={w}:{h}", "dda"))
        cands.append((enc, cpu, "dda"))
    cands += [("mf-hw", cpu, "dda"), ("mf", cpu, "dda"), ("x264", cpu.replace("format=nv12", "format=yuv420p"), "dda")]
    # Tanpa GPU / D3D11 video (VM, Remote Desktop, driver dasar): GDI + encoder CPU
    gdi = (f"scale={w}:{h}:flags=bilinear," if scale else "") + "format=nv12"
    cands += [("mf", gdi, "gdi"), ("x264", gdi.replace("format=nv12", "format=yuv420p"), "gdi")]
    if FORCE_ENCODER:
        forced = [c for c in cands if c[0] == FORCE_ENCODER]
        if forced:
            return forced + [c for c in cands if c[2] == "gdi" and c not in forced]
    return cands


def _ff_cmd(mon, chain, mode, enc_args, tail):
    cmd = [ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-nostdin"]
    if mode == "gdi":
        x, y, w, h = mon["rect"]
        cmd += ["-f", "gdigrab", "-framerate", str(mon.get("fps", 30)), "-offset_x", str(x), "-offset_y", str(y),
                "-video_size", f"{w}x{h}", "-draw_mouse", "1", "-i", "desktop", "-vf", chain]
    else:
        cmd += ["-init_hw_device", f"d3d11va=dx:{mon['adapter']}"]
        if mode == "qsv":
            cmd += ["-init_hw_device", "qsv=qs@dx"]
        cmd += ["-filter_hw_device", "dx", "-filter_complex", chain]
    return cmd + ["-an"] + enc_args + tail


class FFVideo:
    def __init__(self, mon, w, h, fps, kbps, on_frame, on_error):
        self.mon, self.w, self.h, self.fps, self.kbps = mon, w, h, fps, kbps
        self.on_frame, self.on_error = on_frame, on_error
        self.proc = None
        self.stopped = False
        self.kind = "?"
        self.on_ready = None   # dipanggil (dari thread) setelah encoder terpilih dan ffmpeg jalan
        self.err_tail = deque(maxlen=20)

    def _pick(self):
        key = (self.mon["adapter"], self.mon["output"], self.w, self.h, self.fps, _desktop, FORCE_ENCODER)
        cands = _candidates(self.mon, self.w, self.h, self.fps)
        if key in _chain_cache:
            return (_chain_cache[key],) + cands[_chain_cache[key]]
        mon = dict(self.mon, fps=self.fps)
        now = time.monotonic()
        bad = {i for i, t in _chain_bad.get(key, {}).items() if now - t < BAD_TTL}
        dark = None   # kandidat pertama yang jalan tapi gambarnya hitam semua
        for i, (enc, chain, mode) in enumerate(cands):
            if i in bad:
                continue
            if self.stopped:
                raise RuntimeError("dibatalkan")
            cmd = _ff_cmd(mon, chain, mode, _enc_args(enc, self.kbps, self.fps),
                          ["-frames:v", "5", "-f", "flv", "-flvflags", "no_duration_filesize", "pipe:1"])
            ok, why, black = _ff_probe(cmd)
            black = black and _desktop == "Default"   # layar kunci memang bisa hitam
            log(f"Coba {mode}/{enc:6s} {'HITAM' if black else 'OK' if ok else 'gagal'}: "
                f"{chain.split(',', 1)[-1] if ',' in chain else chain}"
                + (f" -> {why}" if why else "") + (f" [desktop {_desktop}]" if SERVICE_MODE else ""))
            if ok and black:
                dark = dark or (i, enc, chain, mode)
            elif ok:
                if mode != "gdi":  # GDI bisa "berhasil" saat layar terkunci: jangan dikunci jadi pilihan tetap
                    _chain_cache[key] = i
                return i, enc, chain, mode
        if bad and not dark:   # sisanya gagal: beri kesempatan lagi yang pernah dicoret, daripada tanpa gambar
            _chain_bad.pop(key, None)
            return self._pick()
        if dark:   # semua kandidat hitam: layarnya memang hitam
            return dark
        raise RuntimeError("Tidak ada encoder H.264 yang jalan (layar terkunci / UAC sedang tampil?)")

    def start(self):
        """Tidak memblokir: uji encoder (bisa belasan detik) jalan di thread sendiri, bukan di event loop."""
        threading.Thread(target=self._start_bg, daemon=True).start()

    def _start_bg(self):
        try:
            self._start()
        except Exception as ex:
            if not self.stopped:
                self.on_error(str(ex))
            return
        if self.stopped:
            self.stop()
        elif self.on_ready:
            self.on_ready()

    def _start(self):
        idx, enc, chain, mode = self._pick()
        if self.stopped:
            return
        self.idx = idx
        self.kind = enc if mode != "gdi" else f"{enc} (gdi)"
        cmd = _ff_cmd(dict(self.mon, fps=self.fps), chain, mode, _enc_args(enc, self.kbps, self.fps),
                      ["-flush_packets", "1", "-f", "flv", "-flvflags", "no_duration_filesize", "pipe:1"])
        self.key = (self.mon["adapter"], self.mon["output"], self.w, self.h, self.fps, _desktop, FORCE_ENCODER)
        self.t_start = time.monotonic()
        self.nframes = 0
        self.nkeys = 0
        self.proc = _ff_popen(cmd)
        proc = self.proc
        threading.Thread(target=self._read_err, args=(proc,), daemon=True).start()
        threading.Thread(target=self._read_flv, args=(proc,), daemon=True).start()
        threading.Thread(target=self._watchdog, args=(proc,), daemon=True).start()

    def mark_bad(self):
        """Klien melapor video encoder ini tidak bisa ditampilkan: jangan dipilih lagi (sampai BAD_TTL)."""
        if getattr(self, "idx", None) is not None:
            _chain_bad.setdefault(self.key, {})[self.idx] = time.monotonic()
            _chain_cache.pop(self.key, None)

    def _watchdog(self, proc):
        """Encoder bisa lolos uji 3 frame tapi lalu diam (pernah terjadi dengan AMF): layar hitam.
        Kalau 5 detik tanpa frame, coret pilihan itu dan pakai kandidat berikutnya."""
        time.sleep(5)
        if self.stopped or self.proc is not proc or self.nframes or proc.poll() is not None:
            return
        log(f"Video {self.kind}: 5 detik tanpa frame, ganti encoder. ffmpeg: "
            + (" | ".join(list(self.err_tail)[-3:]) or "tanpa pesan"))
        _chain_bad.setdefault(self.key, {})[self.idx] = time.monotonic()
        _chain_cache.pop(self.key, None)
        self.proc = None
        try:
            proc.kill()
        except Exception:
            pass
        self._start_bg()   # sama seperti start awal: on_ready (nama encoder baru ke klien) & bersih-bersih kalau dibatalkan

    def _read_err(self, proc):
        for ln in proc.stderr:
            self.err_tail.append(ln.decode(errors="replace").strip())

    def _read_flv(self, proc):
        try:
            for au, key, types in _flv_frames(proc.stdout):
                if self.proc is not proc:
                    return  # proses lama yang sudah diganti watchdog: framenya dibuang
                if self.nframes == 0 or (key and self.nkeys < 2):
                    log(f"Video {self.kind}: frame {self.nframes} key={key} {len(au)} byte NAL={sorted(types)} "
                        f"SPS={'ada' if _has_sps(au) else 'TIDAK ADA'}")
                self.nkeys += key
                self.nframes += 1
                self.on_frame(au, key)
        except (EOFError, OSError, ValueError):
            pass
        if self.proc is not proc:
            return  # sudah diganti watchdog
        if not self.stopped and self.nframes == 0 and time.monotonic() - self.t_start < 8:
            _chain_cache.pop(self.key, None)  # pilihan yang tersimpan ternyata gagal: uji ulang lain kali
        if not self.stopped:
            self.on_error("ffmpeg berhenti: " + (" | ".join(list(self.err_tail)[-3:]) or "tanpa pesan"))

    def request_keyframe(self):
        pass  # ffmpeg membuat keyframe tiap 1 detik

    def stop(self):
        self.stopped = True
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            try:
                self.proc.wait(3)
            except Exception:
                pass


def _avcc_config_to_annexb(b):
    out, p = b"", 5
    try:
        for _ in range(2):  # SPS lalu PPS
            cnt = b[p] & (0x1F if not out else 0xFF)
            p += 1
            for _ in range(cnt):
                n = int.from_bytes(b[p:p + 2], "big")
                out += b"\x00\x00\x00\x01" + b[p + 2:p + 2 + n]
                p += 2 + n
    except IndexError:
        pass
    return out


# =====================================================================
# Input: SendInput
# =====================================================================
ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", W.LONG), ("dy", W.LONG), ("mouseData", W.DWORD), ("dwFlags", W.DWORD),
                ("time", W.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", W.WORD), ("wScan", W.WORD), ("dwFlags", W.DWORD), ("time", W.DWORD),
                ("dwExtraInfo", ULONG_PTR)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", W.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = (W.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
user32.SendInput.restype = W.UINT

MOVE, ABSOLUTE, VIRTUALDESK = 0x0001, 0x8000, 0x4000
WHEEL, HWHEEL = 0x0800, 0x1000
K_EXT, K_UP, K_SCAN = 0x0001, 0x0002, 0x0008

# tombol klien: 0 kiri, 1 tengah, 2 kanan, 3 back, 4 forward -> (down, up, data)
_BTN = {0: (0x2, 0x4, 0), 1: (0x20, 0x40, 0), 2: (0x8, 0x10, 0), 3: (0x80, 0x100, 1), 4: (0x80, 0x100, 2)}

# KeyboardEvent.code -> (scancode set 1, extended)
_SC = {
    "Escape": 0x01, "Minus": 0x0C, "Equal": 0x0D, "Backspace": 0x0E, "Tab": 0x0F,
    "BracketLeft": 0x1A, "BracketRight": 0x1B, "Enter": 0x1C, "ControlLeft": 0x1D,
    "Semicolon": 0x27, "Quote": 0x28, "Backquote": 0x29, "ShiftLeft": 0x2A, "Backslash": 0x2B,
    "Comma": 0x33, "Period": 0x34, "Slash": 0x35, "ShiftRight": 0x36, "NumpadMultiply": 0x37,
    "AltLeft": 0x38, "Space": 0x39, "CapsLock": 0x3A, "ScrollLock": 0x46,
    "Numpad7": 0x47, "Numpad8": 0x48, "Numpad9": 0x49, "NumpadSubtract": 0x4A, "Numpad4": 0x4B,
    "Numpad5": 0x4C, "Numpad6": 0x4D, "NumpadAdd": 0x4E, "Numpad1": 0x4F, "Numpad2": 0x50,
    "Numpad3": 0x51, "Numpad0": 0x52, "NumpadDecimal": 0x53, "IntlBackslash": 0x56,
    "F11": 0x57, "F12": 0x58, "IntlRo": 0x73, "IntlYen": 0x7D,
}
_SC = {k: (v, False) for k, v in _SC.items()}
for _i, _c in enumerate("1234567890"):
    _SC["Digit" + _c] = (0x02 + _i, False)
for _row, _start in (("QWERTYUIOP", 0x10), ("ASDFGHJKL", 0x1E), ("ZXCVBNM", 0x2C)):
    for _i, _c in enumerate(_row):
        _SC["Key" + _c] = (_start + _i, False)
for _i in range(10):
    _SC[f"F{_i + 1}"] = (0x3B + _i, False)
for _i, _sc in enumerate([0x64, 0x65, 0x66, 0x67, 0x68, 0x69, 0x6A, 0x6B, 0x6C, 0x6D, 0x6E, 0x76]):
    _SC[f"F{_i + 13}"] = (_sc, False)
_SC.update({k: (v, True) for k, v in {
    "NumpadEnter": 0x1C, "ControlRight": 0x1D, "NumpadDivide": 0x35, "PrintScreen": 0x37,
    "AltRight": 0x38, "NumLock": 0x45, "Home": 0x47, "ArrowUp": 0x48, "PageUp": 0x49,
    "ArrowLeft": 0x4B, "ArrowRight": 0x4D, "End": 0x4F, "ArrowDown": 0x50, "PageDown": 0x51,
    "Insert": 0x52, "Delete": 0x53, "MetaLeft": 0x5B, "MetaRight": 0x5C, "ContextMenu": 0x5D,
}.items()})
# Tombol yang lebih andal lewat virtual-key
_VK = {"Pause": 0x13, "AudioVolumeMute": 0xAD, "AudioVolumeDown": 0xAE, "AudioVolumeUp": 0xAF,
       "MediaTrackNext": 0xB0, "MediaTrackPrevious": 0xB1, "MediaStop": 0xB2, "MediaPlayPause": 0xB3}


_inq = None


def _input_thread():
    """Semua SendInput lewat satu thread. Di mode service thread ini pindah ke desktop input yang aktif
    (SetThreadDesktop), jadi ketikan & klik sampai ke layar kunci / UAC."""
    attached, hdesk = None, None
    while True:
        arr, n = _inq.get()
        if SERVICE_MODE and attached != _desktop:
            h = user32.OpenInputDesktop(0, False, 0x10000000)  # GENERIC_ALL
            if h and user32.SetThreadDesktop(h):
                if hdesk:
                    user32.CloseDesktop(hdesk)
                attached, hdesk = _desktop, h
            elif h:
                user32.CloseDesktop(h)
        user32.SendInput(n, arr, ctypes.sizeof(INPUT))


def _send(*inputs):
    global _inq
    if _inq is None:
        import queue
        _inq = queue.SimpleQueue()
        threading.Thread(target=_input_thread, daemon=True, name="input").start()
    _inq.put(((INPUT * len(inputs))(*inputs), len(inputs)))


def _mouse(dx=0, dy=0, data=0, flags=0):
    i = INPUT(type=0)
    i.u.mi = MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, 0)
    return i


def _kbd(vk=0, scan=0, flags=0):
    i = INPUT(type=1)
    i.u.ki = KEYBDINPUT(vk, scan, flags, 0, 0)
    return i


class WinInput:
    def __init__(self, capture_rect):
        self.capture = capture_rect
        self.down_keys = set()
        self.down_btns = set()
        self.closed = False

    def move(self, nx, ny):
        nx = min(max(nx, 0.0), 1.0)
        ny = min(max(ny, 0.0), 1.0)
        cx, cy, cw, ch = self.capture
        vx, vy, vw, vh = virtual_screen()
        gx = cx + nx * (cw - 1)
        gy = cy + ny * (ch - 1)
        ax = round((gx - vx) * 65535 / max(vw - 1, 1))
        ay = round((gy - vy) * 65535 / max(vh - 1, 1))
        _send(_mouse(ax, ay, 0, MOVE | ABSOLUTE | VIRTUALDESK))

    def button(self, b, down):
        spec = _BTN.get(b)
        if not spec:
            return
        (self.down_btns.add if down else self.down_btns.discard)(b)
        _send(_mouse(0, 0, spec[2], spec[0] if down else spec[1]))

    def wheel(self, dx, dy):
        ev = []
        if dy:
            ev.append(_mouse(0, 0, int(-dy), WHEEL))
        if dx:
            ev.append(_mouse(0, 0, int(dx), HWHEEL))
        if ev:
            _send(*ev)

    def key(self, code, down):
        if code in _VK:
            (self.down_keys.add if down else self.down_keys.discard)(code)
            _send(_kbd(vk=_VK[code], flags=K_EXT | (0 if down else K_UP)))
            return
        sc = _SC.get(code)
        if not sc:
            return
        (self.down_keys.add if down else self.down_keys.discard)(code)
        flags = K_SCAN | (K_EXT if sc[1] else 0) | (0 if down else K_UP)
        _send(_kbd(scan=sc[0], flags=flags))

    def release_all(self):
        if self.closed:
            return
        for k in list(self.down_keys):
            self.key(k, False)
        for b in list(self.down_btns):
            self.button(b, False)
        self.down_keys.clear()
        self.down_btns.clear()

    def close(self):
        self.release_all()
        self.closed = True


# =====================================================================
# Screen
# =====================================================================
class Screen:
    def __init__(self, name, conf_dir):
        mons = _monitors_full()
        if not mons:
            raise RuntimeError("Tidak ada monitor aktif (DXGI)")
        self.mon = next((m for m in mons if m["name"] == name), None) or \
            max(mons, key=lambda m: m["w"] * m["h"])
        self.name = self.mon["name"]
        self.size = (self.mon["w"], self.mon["h"])
        log(f"Layar {self.name}: {self.mon['label']} di {self.mon['rect']}, GPU {self.mon['gpu']} "
            f"(adapter {self.mon['adapter']}, output {self.mon['output']})")

    def make_input(self):
        return WinInput(self.mon["rect"])

    def video(self, w, h, fps, kbps, on_frame, on_error):
        return FFVideo(self.mon, w, h, fps, kbps, on_frame, on_error)

    def close(self):
        pass


# =====================================================================
# Audio: WASAPI loopback (PyAudioWPatch) -> ffmpeg libopus -> Ogg -> paket Opus
# =====================================================================
def _wav_header(rate, ch):
    """Header WAV untuk aliran tanpa akhir (ukuran 0xFFFFFFFF)."""
    import struct
    ba = ch * 2
    return (b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVEfmt " +
            struct.pack("<IHHIIHH", 16, 1, ch, rate, rate * ba, ba, 16) + b"data" + struct.pack("<I", 0xFFFFFFFF))


class AudioPipeline:
    def __init__(self, bitrate, on_packet, on_error):
        self.bitrate, self.on_packet, self.on_error = bitrate, on_packet, on_error
        self.pa = self.stream = self.proc = None
        self.stopped = False

    def start(self):
        try:
            import pyaudiowpatch as pyaudio
            self.pa = pa = pyaudio.PyAudio()
            api = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
            spk = pa.get_device_info_by_index(api["defaultOutputDevice"])
            if not spk.get("isLoopbackDevice"):
                for lb in pa.get_loopback_device_info_generator():
                    if spk["name"] in lb["name"]:
                        spk = lb
                        break
                else:
                    raise RuntimeError("perangkat loopback tidak ditemukan")
            ch = max(1, int(spk["maxInputChannels"]))
            rate = int(spk["defaultSampleRate"])
            cmd = [ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
                   # WAV (bukan s16le mentah): demuxer-nya bisa dipaksa memotong per 10 ms (-max_size).
                   # s16le memotong per 40 ms dan probing menambah ~1 detik antrean.
                   "-fflags", "nobuffer", "-probesize", "32", "-analyzeduration", "0",
                   "-f", "wav", "-max_size", str(max(1024, rate * ch * 2 // 100)), "-i", "pipe:0",
                   "-af", "aresample=48000", "-ac", "2", "-c:a", "libopus", "-b:a", str(self.bitrate),
                   "-application", "lowdelay", "-frame_duration", "10", "-vbr", "off",
                   "-flush_packets", "1", "-page_duration", "10000", "-f", "ogg", "pipe:1"]
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, bufsize=0, creationflags=CREATE_NO_WINDOW)
            threading.Thread(target=self._read_ogg, daemon=True).start()
            stdin = self.proc.stdin
            stdin.write(_wav_header(rate, ch))

            def cb(data, frames, tinfo, status):
                try:
                    stdin.write(data)
                except Exception:
                    return (None, pyaudio.paAbort)
                return (None, pyaudio.paContinue)

            self.stream = pa.open(format=pyaudio.paInt16, channels=ch, rate=rate, input=True,
                                  input_device_index=spk["index"], frames_per_buffer=rate // 200,
                                  stream_callback=cb)
            self.stream.start_stream()
            log(f"Audio: loopback '{spk['name']}' {rate} Hz {ch} ch")
        except Exception as ex:
            self.on_error(f"audio tidak tersedia: {ex}")
            self.stop()

    def _read_ogg(self):
        f = self.proc.stdout

        def rd(n):
            buf = b""
            while len(buf) < n:
                c = f.read(n - len(buf))
                if not c:
                    raise EOFError
                buf += c
            return buf

        pending = b""
        try:
            while True:
                hdr = rd(27)
                if hdr[:4] != b"OggS":
                    raise EOFError
                segs = rd(hdr[26])
                data = rd(sum(segs))
                p = 0
                for s in segs:
                    pending += data[p:p + s]
                    p += s
                    if s < 255:
                        if pending and not pending.startswith((b"OpusHead", b"OpusTags")):
                            self.on_packet(pending)
                        pending = b""
        except (EOFError, OSError):
            pass

    def stop(self):
        self.stopped = True
        try:
            if self.stream:
                self.stream.stop_stream()
                self.stream.close()
        except Exception:
            pass
        try:
            if self.pa:
                self.pa.terminate()
        except Exception:
            pass
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
        self.stream = self.pa = self.proc = None


# =====================================================================
# Cegah sleep, clipboard
# =====================================================================
class Awake:
    ES_CONTINUOUS, ES_SYSTEM, ES_DISPLAY = 0x80000000, 0x1, 0x2

    def __init__(self):
        self.on = False
        self._stop = threading.Event()
        self._t = None

    def set(self, on):
        if on and not self.on:
            self.on = True
            self._stop.clear()
            self._t = threading.Thread(target=self._run, daemon=True)
            self._t.start()
        elif not on and self.on:
            self.on = False
            self._stop.set()

    def _run(self):
        # status ini milik thread pemanggil, jadi dipegang thread khusus selama ada klien
        kernel32.SetThreadExecutionState(self.ES_CONTINUOUS | self.ES_SYSTEM | self.ES_DISPLAY)
        self._stop.wait()
        kernel32.SetThreadExecutionState(self.ES_CONTINUOUS)


CF_UNICODETEXT = 13
user32.OpenClipboard.argtypes = (W.HWND,)
user32.GetClipboardData.restype = W.HANDLE
user32.GetClipboardData.argtypes = (W.UINT,)
user32.SetClipboardData.restype = W.HANDLE
user32.SetClipboardData.argtypes = (W.UINT, W.HANDLE)
user32.GetClipboardSequenceNumber.restype = W.DWORD
kernel32.GlobalAlloc.restype = W.HGLOBAL
kernel32.GlobalAlloc.argtypes = (W.UINT, ctypes.c_size_t)
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalLock.argtypes = (W.HGLOBAL,)
kernel32.GlobalUnlock.argtypes = (W.HGLOBAL,)
kernel32.GlobalFree.argtypes = (W.HGLOBAL,)


def _open_clip():
    for _ in range(20):
        if user32.OpenClipboard(None):
            return True
        time.sleep(0.02)
    return False


def get_clipboard():
    if not _open_clip():
        return None
    try:
        h = user32.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return None
        p = kernel32.GlobalLock(h)
        if not p:
            return None
        try:
            return ctypes.wstring_at(p)
        finally:
            kernel32.GlobalUnlock(h)
    finally:
        user32.CloseClipboard()


def set_clipboard(text):
    data = text.replace("\r\n", "\n").replace("\n", "\r\n")
    buf = ctypes.create_unicode_buffer(data)
    size = ctypes.sizeof(buf)
    if not _open_clip():
        log("Clipboard sedang dipakai aplikasi lain")
        return False
    try:
        user32.EmptyClipboard()
        h = kernel32.GlobalAlloc(0x0002, size)  # GMEM_MOVEABLE
        p = kernel32.GlobalLock(h)
        ctypes.memmove(p, buf, size)
        kernel32.GlobalUnlock(h)
        if not user32.SetClipboardData(CF_UNICODETEXT, h):
            kernel32.GlobalFree(h)
            return False
        return True
    finally:
        user32.CloseClipboard()


async def clipboard_watch(on_text):
    seq = user32.GetClipboardSequenceNumber()
    while True:
        await asyncio.sleep(0.4)
        s = user32.GetClipboardSequenceNumber()
        if s == seq:
            continue
        seq = s
        try:
            text = get_clipboard()
        except Exception as ex:
            log("Baca clipboard gagal:", ex)
            continue
        if text:
            await on_text(text.replace("\r\n", "\n")[:1 << 20])


# =====================================================================
# Khusus Windows: satu instance, autostart, kotak pesan
# =====================================================================
MUTEX_NAME = "Local\\RemoteDeskHost"
STOP_EVENT = "Local\\RemoteDeskHostStop"
RELOAD_EVENT = "Local\\RemoteDeskHostReload"   # jendela info / --set: pakai config baru (mode biasa)
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

kernel32.CreateMutexW.restype = W.HANDLE
kernel32.CreateEventW.restype = W.HANDLE
kernel32.OpenEventW.restype = W.HANDLE
kernel32.WaitForSingleObject.argtypes = (W.HANDLE, W.DWORD)


def single_instance():
    """True kalau ini satu-satunya host yang jalan."""
    global _mutex
    _mutex = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS


def signal_stop_other():
    h = kernel32.OpenEventW(0x0002, False, STOP_EVENT)  # EVENT_MODIFY_STATE
    if h:
        kernel32.SetEvent(h)
        kernel32.CloseHandle(h)
        return True
    return False


def watch_stop_event(callback):
    h = kernel32.CreateEventW(None, True, False, STOP_EVENT)
    kernel32.ResetEvent(h)   # sisa sinyal "berhenti" untuk host sebelumnya jangan ikut mematikan host ini

    def run():
        kernel32.WaitForSingleObject(h, 0xFFFFFFFF)
        callback()
    threading.Thread(target=run, daemon=True).start()


def signal_reload_other():
    h = kernel32.OpenEventW(0x0002, False, RELOAD_EVENT)  # EVENT_MODIFY_STATE
    if h:
        kernel32.SetEvent(h)
        kernel32.CloseHandle(h)
        return True
    return False


def watch_reload_event(callback):
    h = kernel32.CreateEventW(None, False, False, RELOAD_EVENT)   # auto-reset: sekali sinyal, sekali reload

    def run():
        while kernel32.WaitForSingleObject(h, 0xFFFFFFFF) == 0:
            callback()
    threading.Thread(target=run, daemon=True).start()


def attach_parent_console():
    """Exe tanpa konsol yang dibuka dari cmd/PowerShell: tetap bisa print ke jendela itu."""
    if sys.stdout is not None:
        return
    if kernel32.AttachConsole(ctypes.c_uint32(-1).value):  # ATTACH_PARENT_PROCESS
        try:
            sys.stdout = sys.stderr = open("CONOUT$", "w", buffering=1, encoding="utf-8", errors="replace")
        except OSError:
            pass


def message_box(text, title="RemoteDesk Host", flags=0x40):
    """flags: 0x40 info, 0x4 Yes/No, 0x30 warning. Kembali 6 = Yes."""
    return user32.MessageBoxW(None, text, title, flags | 0x10000)  # MB_SETFOREGROUND


def autostart_cmd():
    exe = Path(sys.executable).resolve()
    if getattr(sys, "frozen", False):
        return f'"{exe}" --quiet'
    pyw = exe.with_name("pythonw.exe")
    return f'"{pyw if pyw.exists() else exe}" "{Path(sys.argv[0]).resolve()}" --quiet'


def set_autostart(on):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, "RemoteDeskHost", 0, winreg.REG_SZ, autostart_cmd())
        else:
            try:
                winreg.DeleteValue(k, "RemoteDeskHost")
            except FileNotFoundError:
                pass


def autostart_enabled():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, "RemoteDeskHost")
            return True
    except OSError:
        return False


def release_instance():
    global _mutex
    if globals().get("_mutex"):
        kernel32.CloseHandle(_mutex)
        _mutex = None


def own_job_and_parent_watch():
    """Worker service: semua anak (ffmpeg) di job milik worker sendiri, dan worker berhenti begitu
    proses induknya (bootloader exe / service) dimatikan."""
    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [("a", ctypes.c_int64), ("b", ctypes.c_int64), ("LimitFlags", W.DWORD),
                    ("c", ctypes.c_size_t), ("d", ctypes.c_size_t), ("e", W.DWORD), ("f", ctypes.c_size_t),
                    ("g", W.DWORD), ("h", W.DWORD), ("io", ctypes.c_uint64 * 6), ("m", ctypes.c_size_t * 4)]
    global _own_job
    kernel32.CreateJobObjectW.restype = W.HANDLE
    kernel32.GetCurrentProcess.restype = W.HANDLE
    _own_job = kernel32.CreateJobObjectW(None, None)
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
    kernel32.SetInformationJobObject.argtypes = (W.HANDLE, ctypes.c_int, ctypes.c_void_p, W.DWORD)
    kernel32.AssignProcessToJobObject.argtypes = (W.HANDLE, W.HANDLE)
    kernel32.SetInformationJobObject(_own_job, 9, ctypes.byref(info), ctypes.sizeof(info))
    if not kernel32.AssignProcessToJobObject(_own_job, kernel32.GetCurrentProcess()):
        log("Job worker gagal:", ctypes.get_last_error())

    ppid = None
    try:
        import win_service
        snap = kernel32.CreateToolhelp32Snapshot(0x2, 0)
        pe = win_service.PROCESSENTRY32W(dwSize=ctypes.sizeof(win_service.PROCESSENTRY32W))
        ok = kernel32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            if pe.th32ProcessID == os.getpid():
                ppid = pe.th32ParentProcessID
                break
            ok = kernel32.Process32NextW(snap, ctypes.byref(pe))
        kernel32.CloseHandle(snap)
    except Exception as ex:
        log("Cari proses induk gagal:", ex)
    # induk langsung (bootloader exe) + proses service; salah satu mati -> worker keluar,
    # supaya service yang dihidupkan ulang SCM tidak bertabrakan dengan worker lama
    pids = {ppid, int(os.environ.get("REMOTEDESK_SUPERVISOR_PID", "0") or 0)} - {None, 0}
    for pid in pids:
        hp = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not hp:
            log("Proses induk", pid, "sudah tidak ada, worker keluar")
            os._exit(0)

        def watch(hp=hp, pid=pid):
            kernel32.WaitForSingleObject(hp, 0xFFFFFFFF)
            log("Proses induk", pid, "berhenti, worker keluar")
            os._exit(0)
        threading.Thread(target=watch, daemon=True).start()

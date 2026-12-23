"""Mode service Windows ("mode penuh"), cara kerjanya sama seperti RustDesk/Parsec/AnyDesk:

    Service "RemoteDeskHost" (SYSTEM, session 0, jalan sejak boot sebelum login)
      |- cloudflared (tunnel tetap hidup walau worker diganti)
      |- worker = RemoteDesk-Host.exe --worker, dijalankan sebagai SYSTEM DI SESSION LAYAR
           (CreateProcessAsUser + token SYSTEM yang session-nya diganti)
           -> bisa merekam & mengetik di desktop "Winlogon": layar kunci, login setelah restart,
              jendela UAC, Ctrl+Alt+Del; dan mengendalikan aplikasi admin (integritas SYSTEM)

Worker minta Ctrl+Alt+Del / kunci layar ke service lewat event bernama (hanya SYSTEM yang boleh).
"""
import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from ctypes import wintypes as W
from pathlib import Path

import plat_windows as P

log = P.log
kernel32, user32 = P.kernel32, P.user32
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
userenv = ctypes.WinDLL("userenv", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

SERVICE_NAME = P.SERVICE_NAME
INSTALL_DIR = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "RemoteDesk"
DATA_DIR = P.DATA_DIR
FILES = ("RemoteDesk-Host.exe", "ffmpeg.exe", "cloudflared.exe", "BACA-SAYA.txt")
FW_RULE = "RemoteDesk Host"

EV_SAS, EV_LOCK, EV_RELOAD = P.EV_SAS, P.EV_LOCK, P.EV_RELOAD
INVALID_SESSION = 0xFFFFFFFF

kernel32.GetCurrentProcess.restype = W.HANDLE
kernel32.CreateJobObjectW.restype = W.HANDLE
kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, W.LPCWSTR)
kernel32.SetInformationJobObject.argtypes = (W.HANDLE, ctypes.c_int, ctypes.c_void_p, W.DWORD)
kernel32.AssignProcessToJobObject.argtypes = (W.HANDLE, W.HANDLE)
kernel32.TerminateJobObject.argtypes = (W.HANDLE, W.UINT)
kernel32.ResumeThread.argtypes = (W.HANDLE,)
kernel32.CloseHandle.argtypes = (W.HANDLE,)
kernel32.WTSGetActiveConsoleSessionId.restype = W.DWORD
kernel32.WaitForMultipleObjects.argtypes = (W.DWORD, ctypes.POINTER(W.HANDLE), W.BOOL, W.DWORD)
kernel32.WaitForMultipleObjects.restype = W.DWORD
kernel32.GetExitCodeProcess.argtypes = (W.HANDLE, ctypes.POINTER(W.DWORD))
kernel32.ResetEvent.argtypes = (W.HANDLE,)
advapi32.OpenProcessToken.argtypes = (W.HANDLE, W.DWORD, ctypes.POINTER(W.HANDLE))
advapi32.DuplicateTokenEx.argtypes = (W.HANDLE, W.DWORD, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                      ctypes.POINTER(W.HANDLE))
advapi32.SetTokenInformation.argtypes = (W.HANDLE, ctypes.c_int, ctypes.c_void_p, W.DWORD)
advapi32.CreateProcessAsUserW.argtypes = (W.HANDLE, W.LPCWSTR, W.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
                                          W.BOOL, W.DWORD, ctypes.c_void_p, W.LPCWSTR, ctypes.c_void_p,
                                          ctypes.c_void_p)
advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
    W.LPCWSTR, W.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p)
advapi32.OpenSCManagerW.restype = W.HANDLE
advapi32.OpenSCManagerW.argtypes = (W.LPCWSTR, W.LPCWSTR, W.DWORD)
advapi32.OpenServiceW.restype = W.HANDLE
advapi32.OpenServiceW.argtypes = (W.HANDLE, W.LPCWSTR, W.DWORD)
advapi32.CloseServiceHandle.argtypes = (W.HANDLE,)
wtsapi32.WTSQueryUserToken.argtypes = (W.ULONG, ctypes.POINTER(W.HANDLE))
wtsapi32.WTSQuerySessionInformationW.argtypes = (W.HANDLE, W.DWORD, ctypes.c_int,
                                                 ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(W.DWORD))
wtsapi32.WTSFreeMemory.argtypes = (ctypes.c_void_p,)
userenv.GetUserProfileDirectoryW.argtypes = (W.HANDLE, W.LPWSTR, ctypes.POINTER(W.DWORD))
shell32.IsUserAnAdmin.restype = W.BOOL


def is_admin():
    try:
        return bool(shell32.IsUserAnAdmin())
    except Exception:
        return False


def self_cmd(*args):
    """Perintah untuk menjalankan program ini lagi (exe PyInstaller atau python + skrip)."""
    if getattr(sys, "frozen", False):
        return [sys.executable, *args]
    return [sys.executable, str(Path(__file__).resolve().with_name("remotedesk_host.py")), *args]


# =====================================================================
# Status service
# =====================================================================
class SERVICE_STATUS(ctypes.Structure):
    _fields_ = [("dwServiceType", W.DWORD), ("dwCurrentState", W.DWORD), ("dwControlsAccepted", W.DWORD),
                ("dwWin32ExitCode", W.DWORD), ("dwServiceSpecificExitCode", W.DWORD),
                ("dwCheckPoint", W.DWORD), ("dwWaitHint", W.DWORD)]


advapi32.QueryServiceStatus.argtypes = (W.HANDLE, ctypes.POINTER(SERVICE_STATUS))


def service_state():
    """None = belum dipasang, selain itu: 1 stopped, 2 starting, 3 stopping, 4 running."""
    scm = advapi32.OpenSCManagerW(None, None, 0x0001)
    if not scm:
        return None
    try:
        svc = advapi32.OpenServiceW(scm, SERVICE_NAME, 0x0004)
        if not svc:
            return None
        try:
            st = SERVICE_STATUS()
            if advapi32.QueryServiceStatus(svc, ctypes.byref(st)):
                return st.dwCurrentState
            return None
        finally:
            advapi32.CloseServiceHandle(svc)
    finally:
        advapi32.CloseServiceHandle(scm)


# =====================================================================
# Pasang / copot (butuh admin; dari klik dua kali otomatis minta izin UAC)
# =====================================================================
class SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [("cbSize", W.DWORD), ("fMask", W.ULONG), ("hwnd", W.HWND), ("lpVerb", W.LPCWSTR),
                ("lpFile", W.LPCWSTR), ("lpParameters", W.LPCWSTR), ("lpDirectory", W.LPCWSTR),
                ("nShow", ctypes.c_int), ("hInstApp", W.HINSTANCE), ("lpIDList", ctypes.c_void_p),
                ("lpClass", W.LPCWSTR), ("hkeyClass", W.HKEY), ("dwHotKey", W.DWORD),
                ("hIconOrMonitor", W.HANDLE), ("hProcess", W.HANDLE)]


shell32.ShellExecuteExW.argtypes = (ctypes.POINTER(SHELLEXECUTEINFOW),)


def run_elevated(args):
    """Jalankan diri sendiri sebagai admin (muncul dialog UAC) lalu tunggu. Kembali exit code / None kalau ditolak."""
    cmd = self_cmd(*args)
    info = SHELLEXECUTEINFOW(cbSize=ctypes.sizeof(SHELLEXECUTEINFOW), fMask=0x40 | 0x100,  # NOCLOSEPROCESS|NOASYNC
                             lpVerb="runas", lpFile=cmd[0], lpParameters=subprocess.list2cmdline(cmd[1:]),
                             nShow=0)
    if not shell32.ShellExecuteExW(ctypes.byref(info)) or not info.hProcess:
        return None
    kernel32.WaitForSingleObject(info.hProcess, 0xFFFFFFFF)
    code = W.DWORD()
    kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
    kernel32.CloseHandle(info.hProcess)
    return code.value


def _run(cmd, check=False):
    r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", creationflags=P.CREATE_NO_WINDOW)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[:3])}: {(r.stdout + r.stderr).strip()[-300:]}")
    return r


def _wait_state(want, timeout=20):
    t = time.monotonic() + timeout
    while time.monotonic() < t:
        if service_state() in want:
            return True
        time.sleep(0.3)
    return False


def _reg_set(path, name, value):
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_DWORD, int(value))


def _reg_del(path, name):
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY) as k:
            winreg.DeleteValue(k, name)
    except OSError:
        pass


POL_SYSTEM = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System"
POL_WU = r"SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate"
POL_AU = POL_WU + r"\AU"
# nilai yang diubah installer; nilai aslinya disimpan dulu lalu dikembalikan saat uninstall
POLICIES = ((POL_SYSTEM, "SoftwareSASGeneration", 1), (POL_AU, "NoAutoRebootWithLoggedOnUsers", 1),
            (POL_WU, "SetActiveHours", 1), (POL_WU, "ActiveHoursStart", 6), (POL_WU, "ActiveHoursEnd", 23))
POWER = ("STANDBYIDLE", "HIBERNATEIDLE")
STATE_FILE = DATA_DIR / "install-state.json"


def _reg_get(path, name):
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
            v, t = winreg.QueryValueEx(k, name)
            return v if t == winreg.REG_DWORD else None
    except OSError:
        return None


def _power_ac(alias):
    """Timeout AC (detik) di skema daya aktif; baris AC adalah angka hex kedua dari akhir."""
    out = _run(["powercfg", "/q", "SCHEME_CURRENT", "SUB_SLEEP", alias]).stdout
    vals = re.findall(r"0x([0-9a-fA-F]{8})\b", out)
    return int(vals[-2], 16) if len(vals) >= 2 else None


def _snapshot():
    """Simpan nilai asli sekali saja (upgrade/pasang ulang tidak menimpanya)."""
    if STATE_FILE.is_file():
        return
    state = {"policies": [[p, n, _reg_get(p, n)] for p, n, _ in POLICIES],
             "power": {a: _power_ac(a) for a in POWER}}
    STATE_FILE.write_text(json.dumps(state, indent=2))


def _restore():
    try:
        state = json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return False
    known = {(p, n) for p, n, _ in POLICIES}
    for p, n, v in state.get("policies", []):
        if (p, n) not in known:
            continue
        if isinstance(v, int):
            _reg_set(p, n, v)
        else:
            _reg_del(p, n)
    changed = False
    for a, v in (state.get("power") or {}).items():
        if a in POWER and isinstance(v, int):
            _run(["powercfg", "/setacvalueindex", "SCHEME_CURRENT", "SUB_SLEEP", a, str(v)])
            changed = True
    if changed:
        _run(["powercfg", "/setactive", "SCHEME_CURRENT"])
    STATE_FILE.unlink(missing_ok=True)
    return True


def install(user_conf=None, for_user=None, port=8765):
    """Pasang/perbarui service. Kembali daftar langkah yang dikerjakan (untuk ditampilkan)."""
    done = []
    if not is_admin():
        raise PermissionError("butuh hak admin")
    if getattr(sys, "frozen", False):   # cek dulu, sebelum menyentuh pemasangan yang sekarang jalan
        here = Path(sys.executable).resolve().parent
        lost = [n for n in ("ffmpeg.exe", "cloudflared.exe")
                if not (here / n).is_file() and not (INSTALL_DIR / n).is_file()]
        if lost:
            raise RuntimeError(" dan ".join(lost) + " tidak ada. Pakai paket lengkap RemoteDesk-Host-windows.zip, "
                               "ekstrak semuanya ke satu folder, lalu ulangi.")
    if service_state() is not None:
        _run(["sc.exe", "stop", SERVICE_NAME])
        _wait_state({1, None})
    # versi biasa (per pengguna) dimatikan supaya port tidak bentrok
    P.signal_stop_other()
    try:
        P.set_autostart(False)
    except OSError:
        pass

    # 1. salin program ke Program Files (exe yang dijalankan SYSTEM tidak boleh bisa diubah pengguna biasa)
    if getattr(sys, "frozen", False):
        src = Path(sys.executable).resolve().parent
        INSTALL_DIR.mkdir(parents=True, exist_ok=True)
        if src != INSTALL_DIR.resolve():
            for name in FILES:
                s = src / name if name != "RemoteDesk-Host.exe" else Path(sys.executable).resolve()
                if not s.is_file():
                    continue
                for i in range(10):
                    try:
                        shutil.copy2(s, INSTALL_DIR / name)
                        break
                    except PermissionError:
                        time.sleep(0.5)
                else:
                    raise RuntimeError(f"gagal menyalin {name} (masih dipakai?)")
        exe_cmd = [str(INSTALL_DIR / "RemoteDesk-Host.exe")]
        done.append(f"Program disalin ke {INSTALL_DIR}")
    else:
        exe_cmd = self_cmd()

    # 2. config bersama di ProgramData, hanya SYSTEM, Administrators dan pemilik PC yang bisa baca (ada password)
    # izin folder dipasang & dicek DULU, baru password disalin ke dalamnya
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    grants = ["*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F"]
    if for_user:
        grants.append(f"{for_user}:(OI)(CI)M")
    _run(["icacls", str(DATA_DIR), "/inheritance:r", "/grant:r", *grants], check=True)
    cfg = DATA_DIR / "config.json"
    # config mode biasa yang lebih baru (mis. password diganti setelah uninstall) yang dipakai
    if user_conf and Path(user_conf).is_file() and (
            not cfg.exists() or Path(user_conf).stat().st_mtime > cfg.stat().st_mtime):
        shutil.copy2(user_conf, cfg)
        _run(["icacls", str(cfg), "/reset"], check=True)   # ikut izin folder, bukan izin asal
        done.append("Config (password, tunnel) dipakai di mode penuh")

    # 3-4. Ctrl+Alt+Del dari service diizinkan; jangan restart sendiri / sleep
    _snapshot()
    for p, n, v in POLICIES:
        _reg_set(p, n, v)
    done.append("Ctrl+Alt+Del jarak jauh diizinkan")
    for k in ("standby-timeout-ac", "hibernate-timeout-ac"):
        _run(["powercfg", "/change", k, "0"])
    done.append("Windows Update tidak restart otomatis saat ada yang login (jam aktif 06.00-23.00)")
    done.append("Sleep & hibernate dimatikan (saat dicolok listrik)")

    # 5. firewall untuk akses LAN (internet lewat tunnel tidak butuh ini)
    _run(["netsh", "advfirewall", "firewall", "delete", "rule", f"name={FW_RULE}"])
    _run(["netsh", "advfirewall", "firewall", "add", "rule", f"name={FW_RULE}", "dir=in", "action=allow",
          "protocol=TCP", f"localport={port}", "profile=private"])

    # 6. service: otomatis sejak boot, hidup lagi kalau mati
    bin_path = subprocess.list2cmdline(exe_cmd + ["--service"])
    if service_state() is None:
        _run(["sc.exe", "create", SERVICE_NAME, "binPath=", bin_path, "start=", "auto",
              "DisplayName=", "RemoteDesk Host"], check=True)
    else:
        _run(["sc.exe", "config", SERVICE_NAME, "binPath=", bin_path, "start=", "auto"], check=True)
    _run(["sc.exe", "description", SERVICE_NAME,
          "Remote desktop RemoteDesk: layar, suara, keyboard & mouse, termasuk layar kunci dan UAC."])
    _run(["sc.exe", "failure", SERVICE_NAME, "reset=", "86400", "actions=",
          "restart/2000/restart/5000/restart/10000"])
    _run(["sc.exe", "start", SERVICE_NAME], check=True)
    if not _wait_state({4}, 30):
        raise RuntimeError("service tidak mau jalan, lihat " + str(DATA_DIR / "service.log"))
    done.append("Service RemoteDeskHost aktif (jalan sejak PC menyala, sebelum login)")
    return done


def uninstall(user_conf=None):
    if not is_admin():
        raise PermissionError("butuh hak admin")
    if service_state() is not None:
        _run(["sc.exe", "stop", SERVICE_NAME])
        if not _wait_state({1, None}, 30):
            raise RuntimeError("service tidak mau berhenti; coba lagi atau restart PC lalu ulangi")
        _run(["sc.exe", "delete", SERVICE_NAME])
        if not _wait_state({None}, 15):
            raise RuntimeError("service belum terhapus (masih dibuka program lain?); tutup services.msc lalu ulangi")
    _run(["netsh", "advfirewall", "firewall", "delete", "rule", f"name={FW_RULE}"])
    _restore()   # kebijakan Windows Update, Ctrl+Alt+Del, dan timeout sleep kembali seperti semula
    # config dikembalikan ke mode biasa supaya password tetap sama
    cfg = DATA_DIR / "config.json"
    if user_conf and cfg.is_file():
        Path(user_conf).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cfg, user_conf)
        cfg.unlink()   # satu sumber saja; pasang ulang memakai config mode biasa
    me = Path(sys.executable).resolve()
    if INSTALL_DIR.is_dir() and INSTALL_DIR.resolve() not in me.parents:
        shutil.rmtree(INSTALL_DIR, ignore_errors=True)


# =====================================================================
# Service (SCM) lewat ctypes
# =====================================================================
SERVICE_MAIN = ctypes.WINFUNCTYPE(None, W.DWORD, ctypes.POINTER(W.LPWSTR))
HANDLER_EX = ctypes.WINFUNCTYPE(W.DWORD, W.DWORD, W.DWORD, ctypes.c_void_p, ctypes.c_void_p)


class SERVICE_TABLE_ENTRYW(ctypes.Structure):
    _fields_ = [("lpServiceName", W.LPWSTR), ("lpServiceProc", SERVICE_MAIN)]


advapi32.StartServiceCtrlDispatcherW.argtypes = (ctypes.POINTER(SERVICE_TABLE_ENTRYW),)
advapi32.RegisterServiceCtrlHandlerExW.restype = W.HANDLE
advapi32.RegisterServiceCtrlHandlerExW.argtypes = (W.LPCWSTR, HANDLER_EX, ctypes.c_void_p)
advapi32.SetServiceStatus.argtypes = (W.HANDLE, ctypes.POINTER(SERVICE_STATUS))

_keep = []  # callback ctypes harus tetap hidup


def run_service(make_tunnel):
    """Dipanggil dengan --service (oleh SCM). make_tunnel() -> objek .start()/.stop() untuk cloudflared."""
    stop = threading.Event()
    status = SERVICE_STATUS(dwServiceType=0x10)  # SERVICE_WIN32_OWN_PROCESS
    h = [None]

    def set_state(state, accept=0, wait=0):
        status.dwCurrentState, status.dwControlsAccepted, status.dwWaitHint = state, accept, wait
        status.dwCheckPoint += 1
        if h[0]:
            advapi32.SetServiceStatus(h[0], ctypes.byref(status))

    def handler(ctrl, evtype, evdata, ctx):
        if ctrl in (1, 5):  # STOP, SHUTDOWN
            set_state(3, 0, 10000)
            stop.set()
        return 0

    def main(argc, argv):
        h[0] = advapi32.RegisterServiceCtrlHandlerExW(SERVICE_NAME, handler_cb, None)
        set_state(4, 0x1 | 0x4)  # RUNNING, terima STOP & SHUTDOWN
        try:
            Supervisor(stop, make_tunnel).run()
        except Exception as ex:
            log("Service error:", repr(ex))
            status.dwWin32ExitCode = 1064
        set_state(1)

    handler_cb, main_cb = HANDLER_EX(handler), SERVICE_MAIN(main)
    _keep.extend([handler_cb, main_cb])
    table = (SERVICE_TABLE_ENTRYW * 2)(SERVICE_TABLE_ENTRYW(SERVICE_NAME, main_cb), SERVICE_TABLE_ENTRYW())
    if not advapi32.StartServiceCtrlDispatcherW(table):
        err = ctypes.get_last_error()
        if err == 1063:  # dijalankan manual, bukan oleh SCM: jalan di depan (untuk uji)
            log("Bukan dari SCM: supervisor jalan langsung (Ctrl+C untuk berhenti)")
            Supervisor(stop, make_tunnel).run()
        else:
            raise OSError(err, "StartServiceCtrlDispatcher gagal")


# =====================================================================
# Supervisor: worker di session layar, ikut pindah kalau session berganti
# =====================================================================
class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", W.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p), ("bInheritHandle", W.BOOL)]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [("cb", W.DWORD), ("lpReserved", W.LPWSTR), ("lpDesktop", W.LPWSTR), ("lpTitle", W.LPWSTR),
                ("dwX", W.DWORD), ("dwY", W.DWORD), ("dwXSize", W.DWORD), ("dwYSize", W.DWORD),
                ("dwXCountChars", W.DWORD), ("dwYCountChars", W.DWORD), ("dwFillAttribute", W.DWORD),
                ("dwFlags", W.DWORD), ("wShowWindow", W.WORD), ("cbReserved2", W.WORD),
                ("lpReserved2", ctypes.c_void_p), ("hStdInput", W.HANDLE), ("hStdOutput", W.HANDLE),
                ("hStdError", W.HANDLE)]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", W.HANDLE), ("hThread", W.HANDLE), ("dwProcessId", W.DWORD), ("dwThreadId", W.DWORD)]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", W.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", W.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", W.DWORD), ("SchedulingClass", W.DWORD)]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [("Basic", JOBOBJECT_BASIC_LIMIT_INFORMATION), ("Io", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


def kill_on_close_job():
    """Job: kalau handle-nya ditutup / pemiliknya mati, semua proses di dalamnya ikut mati (cloudflared dll.).
    Proses di session lain (worker) wajib keluar dari job ini (CREATE_BREAKAWAY_FROM_JOB):
    satu job hanya boleh berisi proses dari satu session."""
    job = kernel32.CreateJobObjectW(None, None)
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.Basic.LimitFlags = 0x2000 | 0x0800  # KILL_ON_JOB_CLOSE | BREAKAWAY_OK
    kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
    return job


def named_event(name, sddl):
    sd = ctypes.c_void_p()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(sd), None):
        raise ctypes.WinError(ctypes.get_last_error())
    sa = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), sd, False)
    kernel32.CreateEventW.argtypes = (ctypes.c_void_p, W.BOOL, W.BOOL, W.LPCWSTR)
    h = kernel32.CreateEventW(ctypes.byref(sa), False, False, name)  # auto-reset
    err = ctypes.get_last_error()
    kernel32.LocalFree(sd)
    if not h or err == 183:  # ERROR_ALREADY_EXISTS: dibuat proses lain, ACL-nya bukan milik kita
        if h:
            kernel32.CloseHandle(h)
        raise OSError(err, f"event {name} sudah dibuat proses lain, ditolak")
    return h


def session_user(sid):
    buf, n = ctypes.c_void_p(), W.DWORD()
    if not wtsapi32.WTSQuerySessionInformationW(None, sid, 5, ctypes.byref(buf), ctypes.byref(n)):  # WTSUserName
        return ""
    try:
        return ctypes.wstring_at(buf.value) if buf.value else ""
    finally:
        wtsapi32.WTSFreeMemory(buf)


def user_profile(sid):
    tok = W.HANDLE()
    if not wtsapi32.WTSQueryUserToken(sid, ctypes.byref(tok)):
        return None
    try:
        buf, n = ctypes.create_unicode_buffer(520), W.DWORD(520)
        if userenv.GetUserProfileDirectoryW(tok, buf, ctypes.byref(n)):
            return buf.value
    finally:
        kernel32.CloseHandle(tok)
    return None


def _env_block(extra):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("_PYI", "_MEIPASS"))}
    env.update(extra)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"  # exe onefile baru: ekstrak sendiri, jangan pakai folder induk
    s = "".join(f"{k}={v}\0" for k, v in sorted(env.items(), key=lambda kv: kv[0].upper())) + "\0"
    return ctypes.create_unicode_buffer(s, len(s))


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", W.DWORD), ("cntUsage", W.DWORD), ("th32ProcessID", W.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", W.DWORD), ("cntThreads", W.DWORD),
                ("th32ParentProcessID", W.DWORD), ("pcPriClassBase", W.LONG), ("dwFlags", W.DWORD),
                ("szExeFile", W.WCHAR * 260)]


kernel32.CreateToolhelp32Snapshot.restype = W.HANDLE
kernel32.CreateToolhelp32Snapshot.argtypes = (W.DWORD, W.DWORD)
kernel32.Process32FirstW.argtypes = (W.HANDLE, ctypes.POINTER(PROCESSENTRY32W))
kernel32.Process32NextW.argtypes = (W.HANDLE, ctypes.POINTER(PROCESSENTRY32W))
kernel32.ProcessIdToSessionId.argtypes = (W.DWORD, ctypes.POINTER(W.DWORD))
kernel32.OpenProcess.restype = W.HANDLE
kernel32.OpenProcess.argtypes = (W.DWORD, W.BOOL, W.DWORD)


def _err(step):
    e = ctypes.get_last_error()
    return OSError(e, f"{step}: {ctypes.FormatError(e).strip()} ({e})")


def _find_pid(exe_name, sid):
    snap = kernel32.CreateToolhelp32Snapshot(0x2, 0)
    if not snap or snap == W.HANDLE(-1).value:
        return None
    try:
        pe = PROCESSENTRY32W(dwSize=ctypes.sizeof(PROCESSENTRY32W))
        ok = kernel32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            if pe.szExeFile.lower() == exe_name:
                s = W.DWORD()
                if kernel32.ProcessIdToSessionId(pe.th32ProcessID, ctypes.byref(s)) and s.value == sid:
                    return pe.th32ProcessID
            ok = kernel32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        kernel32.CloseHandle(snap)
    return None


def _dup_primary(src, step):
    tok = W.HANDLE()
    if not advapi32.DuplicateTokenEx(src, 0x02000000, None, 2, 1, ctypes.byref(tok)):  # Impersonation, Primary
        raise _err(step)
    return tok


def system_token(sid):
    """Token SYSTEM yang berada di session `sid`.
    Cara 1: salin token winlogon.exe di session itu (dipakai banyak software remote).
    Cara 2: salin token service sendiri lalu ganti session-nya (butuh SeTcbPrivilege)."""
    errors = []
    pid = _find_pid("winlogon.exe", sid)
    if pid:
        hp = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if hp:
            try:
                src = W.HANDLE()
                if advapi32.OpenProcessToken(hp, 0x0002 | 0x0008 | 0x0001, ctypes.byref(src)):
                    try:
                        return _dup_primary(src, "DuplicateTokenEx(winlogon)")
                    except OSError as ex:
                        errors.append(str(ex))
                    finally:
                        kernel32.CloseHandle(src)
                else:
                    errors.append(str(_err("OpenProcessToken(winlogon)")))
            finally:
                kernel32.CloseHandle(hp)
        else:
            errors.append(str(_err("OpenProcess(winlogon)")))
    else:
        errors.append(f"winlogon.exe di session {sid} tidak ditemukan")
    cur = W.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0xF01FF, ctypes.byref(cur)):
        raise OSError(5, " | ".join(errors + [str(_err("OpenProcessToken(self)"))]))
    try:
        tok = _dup_primary(cur, "DuplicateTokenEx(self)")
    finally:
        kernel32.CloseHandle(cur)
    s = W.DWORD(sid)
    if not advapi32.SetTokenInformation(tok, 12, ctypes.byref(s), 4):  # TokenSessionId
        e = _err("SetTokenInformation(SessionId)")
        kernel32.CloseHandle(tok)
        raise OSError(e.errno, " | ".join(errors + [str(e)]))
    return tok


def spawn_in_session(sid, cmd, env_extra=None, token=None, desktop="winsta0\\default"):
    """Jalankan cmd di session `sid`. token None = token SYSTEM di session itu."""
    own = token is None
    if own:
        token = system_token(sid)
    si = STARTUPINFOW(cb=ctypes.sizeof(STARTUPINFOW), lpDesktop=desktop)
    pi = PROCESS_INFORMATION()
    line = ctypes.create_unicode_buffer(subprocess.list2cmdline(cmd))
    env = _env_block(env_extra or {})
    flags = 0x08000000 | 0x00000400 | 0x01000000  # NO_WINDOW | UNICODE_ENVIRONMENT | BREAKAWAY_FROM_JOB
    try:
        if not advapi32.CreateProcessAsUserW(token, None, line, None, None, False, flags, env, None,
                                             ctypes.byref(si), ctypes.byref(pi)):
            raise _err("CreateProcessAsUser")
    finally:
        if own:
            kernel32.CloseHandle(token)
    kernel32.CloseHandle(pi.hThread)
    return pi.hProcess, pi.dwProcessId


def _alive(hproc):
    if not hproc:
        return False
    code = W.DWORD()
    kernel32.GetExitCodeProcess(hproc, ctypes.byref(code))
    return code.value == 259  # STILL_ACTIVE


class Supervisor:
    def __init__(self, stop, make_tunnel):
        self.stop = stop
        self.make_tunnel = make_tunnel
        self.worker = None      # (hProcess, session, user)
        self.fast_fails = 0
        self.started = 0

    def start_worker(self, sid, user):
        prof = user_profile(sid) if user else None
        home = prof or os.path.join(os.environ.get("PUBLIC", r"C:\Users\Public"))
        h, pid = spawn_in_session(sid, self_cmd("--worker"), {
            "REMOTEDESK_CONF": str(DATA_DIR), "REMOTEDESK_HOME": home, "REMOTEDESK_USER": user or "",
            "REMOTEDESK_SUPERVISOR_PID": str(os.getpid())})
        self.worker = (h, sid, user)
        self.started = time.monotonic()
        log(f"Worker jalan di session {sid} (pengguna: {user or 'belum login'}, pid {pid})")

    def stop_worker(self, why):
        if not self.worker:
            return
        h, sid, _ = self.worker
        log(f"Worker session {sid} dihentikan: {why}")
        kernel32.TerminateProcess(h, 0)  # worker ikut mati bersama induknya, ffmpeg-nya lewat job worker
        kernel32.CloseHandle(h)
        self.worker = None

    def lock(self, sid):
        tok = W.HANDLE()
        if not wtsapi32.WTSQueryUserToken(sid, ctypes.byref(tok)):
            log("Kunci layar: tidak ada pengguna login")
            return
        try:
            exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "rundll32.exe")
            h, _ = spawn_in_session(sid, [exe, "user32.dll,LockWorkStation"], token=tok)
            kernel32.CloseHandle(h)
            log("Layar dikunci (permintaan klien)")
        except OSError as ex:
            log("Kunci layar gagal:", ex)
        finally:
            kernel32.CloseHandle(tok)

    def sas(self):
        try:
            ctypes.WinDLL("sas").SendSAS(False)
            log("Ctrl+Alt+Del dikirim")
        except Exception as ex:
            log("SendSAS gagal:", ex)

    def run(self):
        log("=" * 50)
        log("Service RemoteDesk mulai, data:", DATA_DIR)
        # semua anak (worker, ffmpeg, cloudflared) ikut mati kalau service mati mendadak
        self.job_all = kill_on_close_job()
        kernel32.AssignProcessToJobObject(self.job_all, kernel32.GetCurrentProcess())
        evs = [named_event(EV_SAS, "D:(A;;GA;;;SY)"), named_event(EV_LOCK, "D:(A;;GA;;;SY)"),
               named_event(EV_RELOAD, "D:(A;;GA;;;SY)(A;;GA;;;BA)(A;;0x00100002;;;IU)")]
        arr = (W.HANDLE * 3)(*evs)
        tunnel = self.make_tunnel()
        tunnel.start()
        while not self.stop.is_set():
            sid = kernel32.WTSGetActiveConsoleSessionId()
            if sid != INVALID_SESSION:
                user = session_user(sid)
                if self.worker:
                    h, wsid, wuser = self.worker
                    if not _alive(h):
                        quick = time.monotonic() - self.started < 15
                        self.fast_fails = self.fast_fails + 1 if quick else 0
                        self.stop_worker("berhenti sendiri")
                    elif wsid != sid:
                        self.stop_worker(f"session layar pindah ke {sid}")
                    elif wuser != user:
                        self.stop_worker(f"pengguna berganti ({wuser or '-'} -> {user or '-'})")
                if not self.worker:
                    wait = min(2 ** self.fast_fails, 30) if self.fast_fails else 0
                    if time.monotonic() - self.started >= wait:
                        try:
                            self.start_worker(sid, user)
                        except OSError as ex:
                            log("Gagal menjalankan worker:", ex)
                            self.fast_fails += 1
                            self.started = time.monotonic()
            r = kernel32.WaitForMultipleObjects(3, arr, False, 500)
            if r in (0, 1):
                # dicek ulang saat dijalankan: hanya untuk layar yang sedang dilayani worker
                cur = kernel32.WTSGetActiveConsoleSessionId()
                if not self.worker or self.worker[1] != cur or not _alive(self.worker[0]):
                    log("Permintaan", "Ctrl+Alt+Del" if r == 0 else "kunci", "diabaikan: session layar berubah")
                elif r == 0:
                    self.sas()
                else:
                    self.lock(cur)
            elif r == 2:
                log("Config berubah: tunnel & worker dimulai ulang")
                tunnel.stop()
                self.stop_worker("config berubah")
                self.fast_fails = 0
                tunnel = self.make_tunnel()
                tunnel.start()
        log("Service berhenti")
        tunnel.stop()
        self.stop_worker("service berhenti")


def signal_event(name):
    h = kernel32.OpenEventW(0x0002, False, name)  # EVENT_MODIFY_STATE
    if not h:
        return False
    kernel32.SetEvent(h)
    kernel32.CloseHandle(h)
    return True

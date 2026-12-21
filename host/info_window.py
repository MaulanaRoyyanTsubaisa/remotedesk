"""Jendela info RemoteDesk Host: password, alamat, LAN, topik, semuanya dengan tombol Salin.

Juga menampilkan status Cloudflare Tunnel secara langsung (diperbarui tiap detik) dan form
untuk memasang domain sendiri (tunnel_token + tunnel_hostname) tanpa baris perintah.

Pemakaian:
    show(src)   # src = objek dengan metode di bawah; jalan sampai jendela ditutup

    src.title()             -> "Mode penuh: AKTIF" dsb.
    src.info()              -> dict: password, url, tunnel_state, tunnel_msg, lan, topic, hostname, token
    src.save_domain(h, t)   -> teks hasil (simpan config & sambungkan ulang tunnel)
    src.stop()              -> None, opsional (tombol "Matikan host"; None = tombol disembunyikan)
"""
import tkinter as tk
import webbrowser
from tkinter import ttk

STATE_TEXT = {
    "ok": ("● Tersambung", "#1a7f37"),
    "connecting": ("● Menghubungkan ke Cloudflare...", "#9a6700"),
    "error": ("● Gagal", "#cf222e"),
    "off": ("● Mati", "#57606a"),
}

TOKEN_HELP = (
    "Cara dapat token: dash.cloudflare.com → Zero Trust → Networks → Tunnels → Create a tunnel "
    "(Cloudflared) → salin perintah install-nya dan tempel di sini (token diambil otomatis).\n"
    "Lalu di tab Public Hostname: domain kamu → Service HTTP → localhost:8765.")


class InfoWindow:
    def __init__(self, src, root=None):
        self.src = src
        self.root = root or tk.Tk()
        r = self.root
        r.title("RemoteDesk Host")
        r.resizable(True, False)
        r.minsize(560, 0)
        try:
            r.attributes("-topmost", True)
            r.after(800, lambda: r.attributes("-topmost", False))
        except tk.TclError:
            pass
        style = ttk.Style(r)
        for theme in ("vista", "clam"):
            if theme in style.theme_names():
                style.theme_use(theme)
                break
        style.configure("Head.TLabel", font=("Segoe UI", 13, "bold"))
        style.configure("Key.TLabel", font=("Segoe UI", 10, "bold"))

        f = ttk.Frame(r, padding=14)
        f.grid(sticky="nsew")
        r.columnconfigure(0, weight=1)
        f.columnconfigure(1, weight=1)

        self.head = ttk.Label(f, style="Head.TLabel")
        self.head.grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 10))

        self.vars = {}
        self.copy_btns = {}
        row = 1
        row = self._field(f, row, "url", "Alamat internet", extra=("Buka", self._open_url))
        self.tunnel_lbl = ttk.Label(f, wraplength=430, justify="left")
        self.tunnel_lbl.grid(row=row, column=1, columnspan=3, sticky="w", pady=(0, 8))
        row += 1
        row = self._field(f, row, "password", "Password", secret=True)
        row = self._field(f, row, "lan", "LAN (satu WiFi)")
        row = self._field(f, row, "topic", "Topik (klien)")

        bar = ttk.Frame(f)
        bar.grid(row=row, column=0, columnspan=4, sticky="ew", pady=(8, 0))
        self.copy_all = ttk.Button(bar, text="Salin semua", command=self._copy_all)
        self.copy_all.pack(side="left")
        ttk.Label(bar, text="  Tempel ke catatan / chat ke diri sendiri, buat dibuka di PC kantor.",
                  foreground="#57606a").pack(side="left")
        row += 1

        box = ttk.LabelFrame(f, text=" Pakai domain sendiri (opsional) ", padding=10)
        box.grid(row=row, column=0, columnspan=4, sticky="ew", pady=(14, 0))
        box.columnconfigure(1, weight=1)
        ttk.Label(box, text="Domain").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.e_host = ttk.Entry(box)
        self.e_host.grid(row=0, column=1, sticky="ew", pady=2)
        ttk.Label(box, text="Token").grid(row=1, column=0, sticky="w", padx=(0, 8))
        self.e_token = ttk.Entry(box, show="•")
        self.e_token.grid(row=1, column=1, sticky="ew", pady=2)
        self.save_btn = ttk.Button(box, text="Simpan & sambungkan", command=self._save)
        self.save_btn.grid(row=0, column=2, rowspan=2, padx=(8, 0), sticky="ns")
        ttk.Label(box, text=TOKEN_HELP, wraplength=520, justify="left", foreground="#57606a").grid(
            row=2, column=0, columnspan=3, sticky="w", pady=(6, 0))
        self.save_msg = ttk.Label(box, wraplength=520, justify="left")
        self.save_msg.grid(row=3, column=0, columnspan=3, sticky="w")
        row += 1

        bottom = ttk.Frame(f)
        bottom.grid(row=row, column=0, columnspan=4, sticky="e", pady=(14, 0))
        if getattr(src, "stop", None):
            ttk.Button(bottom, text="Matikan host", command=self._stop).pack(side="left", padx=(0, 8))
        ttk.Button(bottom, text="Tutup", command=r.destroy).pack(side="left")

        self._prefilled = False
        self.refresh()

    # ---------- baris "label | isian | Salin | ..." ----------
    def _field(self, f, row, key, label, secret=False, extra=None):
        ttk.Label(f, text=label, style="Key.TLabel").grid(row=row, column=0, sticky="w", padx=(0, 10), pady=3)
        v = tk.StringVar()
        e = ttk.Entry(f, textvariable=v, state="readonly", font=("Consolas", 11), width=38,
                      show="•" if secret else "")
        e.grid(row=row, column=1, sticky="ew", pady=3)
        b = ttk.Button(f, text="Salin", width=9, command=lambda: self._copy(key))
        b.grid(row=row, column=2, padx=(6, 0))
        self.vars[key] = v
        self.copy_btns[key] = b
        if secret:
            t = ttk.Button(f, text="Lihat", width=7)
            t.configure(command=lambda: self._toggle(e, t))
            t.grid(row=row, column=3, padx=(6, 0))
        elif extra:
            ttk.Button(f, text=extra[0], width=7, command=extra[1]).grid(row=row, column=3, padx=(6, 0))
        return row + 1

    def _toggle(self, entry, btn):
        hidden = entry.cget("show") != ""
        entry.configure(show="" if hidden else "•")
        btn.configure(text="Sembunyi" if hidden else "Lihat")

    def _clip(self, text):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update()   # Windows: isi clipboard tetap ada walau jendela ditutup

    def _flash(self, btn, text):
        old = btn.cget("text")
        btn.configure(text="Tersalin ✓")
        self.root.after(1400, lambda: btn.configure(text=old))

    def _copy(self, key):
        val = self.vars[key].get()
        if key == "url" and not val.startswith("http"):
            return
        self._clip(val)
        self._flash(self.copy_btns[key], val)

    def _copy_all(self):
        i = self.src.info()
        text = (f"RemoteDesk\nAlamat   : {i['url']}\nPassword : {i['password']}\n"
                f"LAN      : {i['lan']}\nTopik    : {i['topic']}\n")
        self._clip(text)
        self._flash(self.copy_all, text)

    def _open_url(self):
        u = self.vars["url"].get()
        if u.startswith("http"):
            webbrowser.open(u)

    def _save(self):
        try:
            msg = self.src.save_domain(self.e_host.get().strip(), self.e_token.get().strip())
        except Exception as ex:   # izin file, dsb.
            msg = f"Gagal menyimpan: {ex}"
        self.save_msg.configure(text=msg)

    def _stop(self):
        self.src.stop()
        self.root.destroy()

    # ---------- isi diperbarui tiap detik ----------
    def refresh(self):
        try:
            i = self.src.info()
            self.head.configure(text=self.src.title())
            for k in ("url", "password", "lan", "topic"):
                if self.vars[k].get() != str(i.get(k, "")):
                    self.vars[k].set(str(i.get(k, "")))
            txt, color = STATE_TEXT.get(i.get("tunnel_state"), ("● " + str(i.get("tunnel_state")), "#57606a"))
            if i.get("tunnel_msg"):
                txt += "  —  " + i["tunnel_msg"]
            self.tunnel_lbl.configure(text=txt, foreground=color)
            if not self._prefilled:
                self._prefilled = True
                self.e_host.insert(0, i.get("hostname") or "")
                self.e_token.insert(0, i.get("token") or "")
        except Exception as ex:
            self.tunnel_lbl.configure(text=f"Tidak bisa membaca status: {ex}", foreground="#cf222e")
        self.root.after(1000, self.refresh)

    def run(self):
        self.root.mainloop()


def show(src):
    InfoWindow(src).run()

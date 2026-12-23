"""Buat file identitas exe untuk PyInstaller --version-file (tab Details di Properties, Task Manager, judul UAC).

    python packaging/version_info.py NAMA_EXE "Keterangan" versi keluaran.txt
"""
import re
import sys

AUTHOR = "Maulana Royyan Tsubaisa"

name, desc, version, out = sys.argv[1:]
nums = ([int(x) for x in re.findall(r"\d+", version)] + [0, 0, 0, 0])[:4]
strings = {
    "CompanyName": AUTHOR, "FileDescription": desc, "FileVersion": ".".join(map(str, nums)),
    "InternalName": name, "LegalCopyright": f"Copyright (c) 2026 {AUTHOR}. MIT License.",
    "OriginalFilename": name + ".exe", "ProductName": "RemoteDesk", "ProductVersion": version.lstrip("v"),
    "Comments": f"Dibuat oleh {AUTHOR}",
}
body = ", ".join(f"StringStruct({k!r}, {v!r})" for k, v in strings.items())
with open(out, "w", encoding="utf-8") as f:
    f.write(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={tuple(nums)}, prodvers={tuple(nums)}, mask=0x3f, flags=0x0, OS=0x40004,
                    fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[StringFileInfo([StringTable('040904B0', [{body}])]),
        VarFileInfo([VarStruct('Translation', [1033, 1200])])])
""")

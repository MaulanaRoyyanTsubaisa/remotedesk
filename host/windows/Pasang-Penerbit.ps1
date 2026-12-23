<#
Ganti "Unknown publisher" di jendela izin Windows (UAC) menjadi "Maulana Royyan Tsubaisa", KHUSUS di PC ini.

Yang dilakukan: membuat sertifikat penandatangan di PC ini, membuat PC ini mempercayainya, lalu menandatangani
RemoteDesk*.exe di folder yang sama. Kunci rahasianya tidak bisa diekspor dan tidak pernah keluar dari PC ini.
Jalankan hanya di PC milik sendiri (butuh admin). Di PC lain tulisannya tetap "Unknown publisher".

  powershell -ExecutionPolicy Bypass -File Pasang-Penerbit.ps1            tandatangani saja
  powershell -ExecutionPolicy Bypass -File Pasang-Penerbit.ps1 -Pasang    tandatangani lalu pasang/perbarui mode penuh
  powershell -ExecutionPolicy Bypass -File Pasang-Penerbit.ps1 -Hapus     hapus sertifikatnya dari PC ini
#>
param([switch]$Pasang, [switch]$Hapus)
$ErrorActionPreference = "Stop"
$subject = "CN=Maulana Royyan Tsubaisa, O=RemoteDesk"

$me = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
  Write-Host "Buka PowerShell sebagai Administrator dulu, lalu ulangi." -ForegroundColor Red
  exit 1
}

if ($Hapus) {
  foreach ($s in "My", "Root") {
    Get-ChildItem "Cert:\LocalMachine\$s" | Where-Object { $_.Subject -eq $subject } | ForEach-Object {
      if ($_.HasPrivateKey) { Remove-Item $_.PSPath -DeleteKey } else { Remove-Item $_.PSPath }
    }
  }
  Write-Host "Sertifikat RemoteDesk sudah dihapus dari PC ini."
  exit 0
}

$cert = Get-ChildItem Cert:\LocalMachine\My -CodeSigningCert |
  Where-Object { $_.Subject -eq $subject -and $_.HasPrivateKey -and $_.NotAfter -gt (Get-Date).AddDays(30) } |
  Select-Object -First 1
if (-not $cert) {
  $cert = New-SelfSignedCertificate -Type CodeSigningCert -Subject $subject -FriendlyName "RemoteDesk (Maulana Royyan Tsubaisa)" `
    -CertStoreLocation Cert:\LocalMachine\My -KeyExportPolicy NonExportable -HashAlgorithm SHA256 -NotAfter (Get-Date).AddYears(5)
}
$root = New-Object Security.Cryptography.X509Certificates.X509Store("Root", "LocalMachine")
$root.Open("ReadWrite")
$root.Add((New-Object Security.Cryptography.X509Certificates.X509Certificate2(,$cert.RawData)))   # tanpa kunci rahasia
$root.Close()

$exes = @(Get-ChildItem $PSScriptRoot -Filter "RemoteDesk*.exe")
if (-not $exes) { Write-Host "Tidak ada RemoteDesk*.exe di $PSScriptRoot" -ForegroundColor Red; exit 1 }
# file yang sedang jalan tidak bisa ditandatangani: tutup RemoteDesk yang dibuka dari folder ini saja
Get-Process RemoteDesk* -ErrorAction SilentlyContinue | Where-Object { $exes.FullName -contains $_.Path } | ForEach-Object {
  Write-Host "Menutup $($_.Name) yang sedang terbuka..."
  Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
  Wait-Process -Id $_.Id -Timeout 10 -ErrorAction SilentlyContinue
}
foreach ($f in $exes) {
  Unblock-File $f.FullName
  $r = $null
  # cap waktu membuat tanda tangan tetap berlaku setelah sertifikat kedaluwarsa; tanpa internet tetap jalan
  try { $r = Set-AuthenticodeSignature $f.FullName $cert -HashAlgorithm SHA256 -TimestampServer "http://timestamp.digicert.com" } catch {}
  if (-not $r -or $r.Status -ne "Valid") { $r = Set-AuthenticodeSignature $f.FullName $cert -HashAlgorithm SHA256 }
  Write-Host ("{0}: {1} ({2})" -f $f.Name, $r.Status, $r.SignerCertificate.Subject)
  if ($r.Status -ne "Valid") { exit 1 }
}

if ($Pasang) {
  $p = Start-Process (Join-Path $PSScriptRoot "RemoteDesk-Host.exe") -ArgumentList "--install-service", "--quiet" -Wait -PassThru
  $dir = Join-Path $env:ProgramFiles "RemoteDesk"
  $hilang = @("RemoteDesk-Host.exe", "ffmpeg.exe", "cloudflared.exe" | Where-Object { -not (Test-Path (Join-Path $dir $_)) })
  if ($p.ExitCode -ne 0 -or $hilang) {
    Write-Host "Pemasangan GAGAL (kode $($p.ExitCode)). File yang hilang: $($hilang -join ', ')" -ForegroundColor Red
    Write-Host "Kalau ada yang hilang, pakai paket lengkap RemoteDesk-Host-windows."
    exit 1
  }
  Write-Host "Mode penuh terpasang dan jalan." -ForegroundColor Green
}

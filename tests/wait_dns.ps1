param([string]$Url)
# Tunggu alamat trycloudflare baru terdaftar, tanya langsung ke DNS induknya. Bertanya lewat DNS biasa terlalu
# cepat membuat jawaban "tidak ada" tersimpan lama di cache mereka, dan tes gagal walau tunnel-nya sehat.
$name = ([Uri]$Url).Host
$ns = (Resolve-DnsName trycloudflare.com -Type NS -ErrorAction SilentlyContinue | Where-Object NameHost).NameHost | Select-Object -First 1
$t0 = Get-Date
$a = $null
while (((Get-Date) - $t0).TotalSeconds -lt 180) {
  $a = Resolve-DnsName $name -Server $ns -Type A -DnsOnly -ErrorAction SilentlyContinue | Where-Object IPAddress
  if ($a) { break }
  Start-Sleep 3
}
"::notice title=dns::$name lewat $ns -> $(if ($a) { $a[0].IPAddress } else { 'TIDAK ADA' }) setelah $([int]((Get-Date) - $t0).TotalSeconds) detik"

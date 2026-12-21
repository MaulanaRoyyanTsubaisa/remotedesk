// Uji di Chrome sungguhan: login ke host, tunggu video ter-decode (WebCodecs), cek layarnya tidak hitam.
//   node tests/browser_check.mjs http://127.0.0.1:8765 PASSWORD nama-hasil [detik]
// Hasil: nama-hasil.png (screenshot) dan nama-hasil.json (fps, kecerahan, pesan konsol). Kode keluar 0 = gambar tampil.
import { chromium } from "playwright";
import { writeFileSync } from "fs";

const [url, pw, out = "browser", secs = "15"] = process.argv.slice(2);
const rep = { url, ok: false, decFps: [], brightness: null, toasts: [], console: [], error: null };
let browser;
try {
  browser = await chromium.launch({ channel: "chrome", headless: true });  // Chrome asli: punya decoder H.264
  const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
  page.on("console", (m) => rep.console.push(`${m.type()}: ${m.text()}`.slice(0, 300)));
  page.on("pageerror", (e) => rep.console.push(`pageerror: ${e.message}`.slice(0, 300)));
  await page.goto(url);
  await page.fill("#pw", pw);
  await page.click("#lf button[type=submit]");
  const t0 = Date.now();
  while (Date.now() - t0 < Number(secs) * 1000) {
    await page.waitForTimeout(1000);
    const s = await page.evaluate(() => ({
      fps: typeof decFps === "number" ? decFps : -1,
      msg: document.getElementById("msg")?.textContent || "",
      err: document.getElementById("err")?.textContent || "",
    }));
    rep.decFps.push(s.fps);
    if (s.msg && !rep.toasts.includes(s.msg)) rep.toasts.push(s.msg);
    if (s.err) rep.error = "login: " + s.err;
  }
  // rata-rata kecerahan kanvas video (0 = hitam pekat)
  rep.brightness = await page.evaluate(() => {
    const cv = document.getElementById("cv");
    const d = cv.getContext("2d").getImageData(0, 0, cv.width, cv.height).data;
    let sum = 0, n = 0;
    for (let i = 0; i < d.length; i += 4 * 97) { sum += d[i] + d[i + 1] + d[i + 2]; n++; }
    return Math.round(sum / n / 3);
  });
  await page.screenshot({ path: `${out}.png` });
  rep.ok = rep.decFps.some((f) => f > 0) && rep.brightness > 3;
} catch (e) {
  rep.error = String(e).slice(0, 500);
} finally {
  if (browser) await browser.close();
}
writeFileSync(`${out}.json`, JSON.stringify(rep, null, 2));
console.log(JSON.stringify({ ok: rep.ok, decFps: rep.decFps, brightness: rep.brightness, toasts: rep.toasts, error: rep.error }));
process.exit(rep.ok ? 0 : 1);

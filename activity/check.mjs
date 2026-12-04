/**
 * Activity 前端的出版前檢查。
 *
 *     npm run check
 *
 * ## 為什麼有這支
 *
 * Dependabot 報了 zod 的 CVE-2023-54404（< 4.6.6，大量陣列可以把記憶體吃爆）。
 * 查下去發現三件事：
 *
 *   1. @discord/embedded-app-sdk **把 zod 包在自己的 dist 裡**（output/lib/zod/），
 *      執行期的 .mjs 都是 import 那一包。package.json 宣告的 `zod` 只出現在
 *      .d.ts，是型別用的，執行期會被抹掉。
 *   2. 所以 node_modules 裡那包 zod 升不升級，**打包出來的 static/sdk.js
 *      一個位元都不會變**（實測：升級前後 md5 相同）。
 *   3. 內建那包是 zod 3，沒有 CVE 講的 $ZodArray／handleArrayResult 那段實作 ——
 *      那是 zod 4 的 core。GitHub 的影響範圍寫 "< 4.6.6"，把整個 3.x 也掃進去了。
 *
 * package.json 仍然用 overrides 鎖 zod ^4.6.7：那讓相依圖是乾淨的
 * （npm audit 0 vulnerabilities、Dependabot 不再報），而且因為是型別用的，
 * 不影響任何出貨的程式。
 *
 * **真正要守的是第 1 點。** 哪天 SDK 改成不再內建、直接 import 真的 zod，
 * 那個 overrides 就會從「沒差」變成「把 SDK 餵了一個它沒宣告支援的大版本」。
 * 下面第二個測試就是在守這件事。
 */
import { readFileSync, readdirSync } from "node:fs";
import { createContext, runInContext } from "node:vm";

let pass = 0, fail = 0;

function t(name, fn) {
  try { fn(); console.log("  ✅", name); pass++; }
  catch (e) { console.log("  ❌", name, "→", String(e.message).split("\n")[0].slice(0, 160)); fail++; }
}

const SDK = "node_modules/@discord/embedded-app-sdk/output";

console.log("── 相依圖 ──");
t("node_modules 的 zod ≥ 4.6.6（CVE-2023-54404 修掉的版本）", () => {
  const v = JSON.parse(readFileSync("node_modules/zod/package.json", "utf8")).version;
  const [maj, min, pat] = v.split("-")[0].split(".").map(Number);
  if (!(maj > 4 || (maj === 4 && (min > 6 || (min === 6 && pat >= 6)))))
    throw new Error(`裝到的是 zod ${v}`);
});

t("SDK 執行期仍然只用自己內建的 zod，沒去吃 node_modules 那包", () => {
  const offenders = [];
  const walk = (dir) => {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      const p = `${dir}/${entry.name}`;
      if (entry.isDirectory()) { if (entry.name !== "lib") walk(p); continue; }
      if (!/\.(mjs|cjs|js)$/.test(entry.name)) continue;
      if (/(from|require\()\s*['"]zod['"]/.test(readFileSync(p, "utf8"))) offenders.push(p);
    }
  };
  walk(SDK);
  if (offenders.length)
    throw new Error("SDK 改成直接 import zod 了，overrides 會真的影響出貨程式，"
      + "要重新評估：" + offenders.slice(0, 3).join(", "));
});

console.log("── SDK 的 schema（跑的是 SDK 內建的那包 zod）──");
const resp = await import(`./${SDK}/schema/responses.mjs`);
const good = {
  access_token: "abc123",
  user: { id: "123456789012345678", username: "someone", discriminator: "0",
          global_name: "Someone", avatar: "f".repeat(32), public_flags: 0 },
  scopes: ["identify", "rpc.activities.write"],
  expires: "2026-12-31T00:00:00.000Z",
  application: { id: "987654321098765432", name: "app", description: "", icon: null, rpc_origins: [] },
};

t("合法的 authenticate 回應通得過", () => {
  if (resp.AuthenticateResponse.parse(good).user?.id !== good.user.id)
    throw new Error("解析出來的內容不對");
});
t("多餘欄位會被保留（SDK 用 .passthrough()）", () => {
  if (resp.AuthenticateResponse.parse({ ...good, extra_field: "x" }).user?.id !== good.user.id)
    throw new Error("壞掉了");
});
t("缺欄位會被擋下來", () => {
  if (resp.AuthenticateResponse.safeParse({ access_token: "x" }).success)
    throw new Error("居然通過了，驗證形同失效");
});
t("型別錯了會被擋下來", () => {
  if (resp.AuthenticateResponse.safeParse({ ...good, user: "不是物件" }).success)
    throw new Error("居然通過了，驗證形同失效");
});

console.log("── 打包出來的 static/sdk.js ──");
// SDK 一載入就會讀 location／document，建構時還會摸 postMessage 的對象，
// 所以假的瀏覽器環境要給到這個程度才跑得起來
function loadBundle(file) {
  const location = {
    origin: "https://1234.discordsays.com",
    href: "https://1234.discordsays.com/",
    // SDK 會驗這串 query（Discord 真的會帶這些），少一個就建不起來 ——
    // 也就是說下面那個測試真的有把它的驗證跑過一遍
    search: "?frame_id=abc&instance_id=def&platform=desktop&channel_id=1&guild_id=1",
    hostname: "1234.discordsays.com", protocol: "https:",
  };
  const sandbox = {
    console, location,
    document: { location, referrer: "", addEventListener() {}, createElement: () => ({ style: {} }) },
    navigator: { userAgent: "node" },
    addEventListener() {}, removeEventListener() {}, setTimeout, clearTimeout,
    URL, URLSearchParams, MessageEvent: globalThis.MessageEvent, EventTarget,
    crypto: globalThis.crypto, Promise, JSON, Object, Array, Error, TypeError,
    opener: null, parent: { postMessage() {} }, frames: [],
  };
  sandbox.window = sandbox; sandbox.globalThis = sandbox; sandbox.self = sandbox;
  createContext(sandbox);
  runInContext(readFileSync(file, "utf8"), sandbox);
  return sandbox.window;
}

t("載入後掛得上 window.DiscordSDK（app.js 只靠這一個）", () => {
  if (typeof loadBundle("static/sdk.js").DiscordSDK !== "function")
    throw new Error("window.DiscordSDK 不是建構函式");
});
t("建得出 SDK 實例（query 驗證與 RPC 設定都是這時候跑的）", () => {
  const sdk = new (loadBundle("static/sdk.js").DiscordSDK)("1278965564408332370");
  if (typeof sdk?.ready !== "function") throw new Error("建出來的東西沒有 ready()");
});

console.log(`\n${pass} 過 / ${fail} 失敗`);
process.exit(fail ? 1 : 0);

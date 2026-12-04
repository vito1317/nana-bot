/**
 * 把 Discord 的 Embedded App SDK 打包成 static/sdk.js。
 *
 * 原本這包是手動跑 esbuild 生出來的，repo 裡沒有留指令 —— 結果就是
 * 要升相依套件時沒人知道怎麼重建。這支就是那個指令。
 *
 *     npm install && npm run build
 *
 * 產物是 IIFE，載入後掛上 window.DiscordSDK（static/app.js 只用這一個）。
 * index.html 用 ?v= 帶版號，activity.py 取 app.js／sdk.js 的最後修改時間
 * 自動算出來，不用手改。
 *
 * ## 關於 zod
 *
 * SDK **把 zod 包在自己的 dist 裡**（output/lib/zod/），執行期 import 的是
 * 那一包；package.json 宣告的 `zod` 只出現在 .d.ts，是型別用的。
 * 所以 node_modules 那包 zod 換版本，這裡打包出來的東西不會變
 * （實測：鎖成 ^4.6.7 之後重建，md5 跟升級前一模一樣）。
 *
 * package.json 還是鎖了，理由只是讓相依圖乾淨（CVE-2023-54404）。
 * 細節和「哪天 SDK 不再內建 zod 就要重新評估」的守門測試在 check.mjs。
 * 升 SDK 版本時請重跑一次 npm run check 再出版。
 */
import { build } from "esbuild";
import { writeFileSync, mkdirSync, statSync } from "node:fs";

mkdirSync("tmp", { recursive: true });
writeFileSync(
  "tmp/entry.js",
  'import { DiscordSDK } from "@discord/embedded-app-sdk";\n' +
    "window.DiscordSDK = DiscordSDK;\n"
);

await build({
  entryPoints: ["tmp/entry.js"],
  bundle: true,
  minify: true,
  format: "iife",
  target: ["es2020"],
  outfile: "static/sdk.js",
  logLevel: "info",
});

const { size } = statSync("static/sdk.js");
console.log(`static/sdk.js → ${(size / 1024).toFixed(1)} KB`);

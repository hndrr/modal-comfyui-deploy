import {studioAssets} from "./generated/studio.ts";

const HTML = `<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Split Studio</title>
<link rel="icon" href="data:,"><link rel="stylesheet" href="/studio/app.css"></head><body><div id="root"></div>
<script src="/studio/app.js"></script></body></html>`;
// react-aria's static [data-react-aria-pressable] touch-action style.
const CSP = "default-src 'none'; script-src 'self'; style-src 'self' 'sha256-38RhXrc7EdReTKsOm23ZPOCUgniTUUcjky8QOOrQx6o='; img-src 'self' blob: data:; media-src 'self' blob:; " +
  "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'";

// The Studio page has no configuration: it calls the same-origin REST API.
export function studioPage(request:Request):Response {
  if (!studioAssets) return new Response("Not found.", {status:404});
  if (!["GET","HEAD"].includes(request.method)) return new Response(null, {status:405, headers:{Allow:"GET, HEAD"}});
  const path = new URL(request.url).pathname;
  const [body, type] = path === "/studio" || path === "/studio/" ? [HTML, "text/html; charset=utf-8"]
    : path === "/studio/app.js" ? [studioAssets.script, "text/javascript; charset=utf-8"]
    : path === "/studio/app.css" ? [studioAssets.css, "text/css; charset=utf-8"] : [null, ""];
  if (body === null) return new Response("Not found.", {status:404});
  return new Response(request.method === "HEAD" ? null : body, {headers:{"Content-Type":type, "Cache-Control":"private, no-cache",
    "Content-Security-Policy":CSP, "X-Content-Type-Options":"nosniff", "Referrer-Policy":"same-origin"}});
}

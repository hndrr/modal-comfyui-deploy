import {dashboardCss, dashboardScript} from "./generated/dashboard.ts";

export function dashboardHtml(tool: string, browserOrigin: string, linkBase?: string|null) {
  const config = JSON.stringify({tool, browserOrigin, linkBase}).replaceAll("<", "\\u003c");
  return `<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>ComfyUI Split</title>
<style>${dashboardCss}</style></head><body><div id="root"></div>
<script>window.splitDashboardConfig=${config};</script><script>${dashboardScript}</script></body></html>`;
}

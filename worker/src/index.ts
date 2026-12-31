import {strongVideoVersion} from "./media.ts";
import {browserReview} from "./job-review.ts";
import { splitGui } from "./split-guis.ts";
import { mediaDocument } from "./media-document.ts";
import { remoteMcp } from "./remote-mcp.ts";
import {mediaSender, savedOutputRequest} from "./saved-media.ts";
import {MediaDelivery} from "./media-delivery.ts";
import {STUDIO_API, studioApi, studioMedia} from "./studio-api.ts";
export {AiBudget} from "./ai-budget.ts";
import { createLocalJWKSet, jwtVerify, type JSONWebKeySet } from "jose";

/**
 * Cloudflare Access で認証済みのリクエストだけを、Modal 上の ComfyUI へ中継する
 * リバースプロキシ。
 *
 * 責務は 4 つだけで、ComfyUI のパスや API は一切解釈しない。
 *   1. Access の JWT を検証する（不在・不正なら 403 = fail-closed）
 *   2. Modal-Key / Modal-Secret を付与する
 *   3. WebSocket（ComfyUI の /ws）を透過する
 *   4. Modal のホスト名を指す Location ヘッダーを書き換える
 *
 * 設計の背景は docs/design/cloudflare-access.md を参照。
 */

export interface Env {
  /**
   * 公開ホスト名 → Modal のオリジン、の JSON マップ。
   *
   * ホスト名も Modal の URL も環境固有の値なので、リポジトリには置かず
   * まとめて 1 つの secret に入れる。
   *
   * 例:
   * {
   *   "comfy.example.com": "https://<workspace>--comfyui-ui.modal.run",
   *   "model.example.com": "https://<workspace>--preserve-model-web.modal.run"
   * }
   */
  MODAL_ORIGINS: string;
  /** Optional extra hosts, without replacing the encrypted production map. */
  MODAL_ADDITIONAL_ORIGINS?: string;
  /** Single split UI host -> origin; independent of MCP and other encrypted host maps. */
  SPLIT_UI_ORIGIN?: string;
  /** Owner and fixed Modal origins for the two browser management pages. */
  SPLIT_ADMIN_GUIS?: string;
  ASSET_MANAGER_UI: Fetcher;
  /** Modal origin -> { key, secret }; keep credentials for other workspaces intact. */
  MODAL_PROXY_CREDENTIALS?: string;
  /** Dedicated MCP service identity: { client_id, hostname, origin }. No client secret. */
  SPLIT_MCP_ACCESS?: string;
  /** Remote public hostname, dedicated audience, owner email, and existing split hostname. */
  SPLIT_REMOTE_MCP?: string;
  /** Access service-token Client IDs allowed on /studio/api/v1 only: {"client_ids":[...]}. */
  SPLIT_STUDIO_API?: string;
  /** Workers AI and its daily free-allocation counter, used by Studio's prompt enhancement. */
  AI?: Ai;
  AI_BUDGET?: DurableObjectNamespace;
  /** Fixed endpoint for saved outputs and Studio inputs: {hostname, origin}. Uses the split's existing Proxy Auth. */
  SPLIT_MEDIA_ORIGIN?: string;
  /** Optional external delivery service: {origin, source_id, token}. */
  MEDIA_DELIVERY?: string;
  /** Operator-configured API origin to use with the existing service credential. */
  MEDIA_DELIVERY_API_ORIGIN?: string;
  MEDIA_DELIVERY_LINK_BASE?: string;
  /** Exact verified Azure storage hosts used by ChatGPT attachments, comma separated. */
  SPLIT_ATTACHMENT_BLOB_HOSTS?: string;
  /** 例: https://<team-name>.cloudflareaccess.com */
  TEAM_DOMAIN: string;
  /** Access アプリの Application Audience (AUD) Tag */
  POLICY_AUD: string;
  /** Modal Proxy Auth Token の ID（wk- 始まり） */
  MODAL_KEY: string;
  /** Modal Proxy Auth Token の Secret（ws- 始まり） */
  MODAL_SECRET: string;
}

const ACCESS_JWT_HEADER = "Cf-Access-Jwt-Assertion";
const ACCESS_JWT_COOKIE = "CF_Authorization";
const ACCESS_COOKIES = new Set([ACCESS_JWT_COOKIE, "CF_Binding", "CF_Session", "CF_AppSession", "CF_Device"]);

const REQUIRED_CONFIG_KEYS = [
  "MODAL_ORIGINS",
  "TEAM_DOMAIN",
  "POLICY_AUD",
  "MODAL_KEY",
  "MODAL_SECRET",
] as const satisfies readonly (keyof Env)[];

const JWKS_TTL_MS = 10 * 60 * 1000;

/**
 * キャッシュするのは JWKS の **JSON（プレーンなオブジェクト）だけ**。
 *
 * `createRemoteJWKSet` の戻り値をモジュールスコープに置いてはいけない。Workers は
 * あるリクエストのコンテキストで生成された I/O オブジェクトを別のリクエストから
 * 使うことを禁じており、2 回目以降の検証が必ず例外になる。
 * 素の JSON なら I/O を持たないので、リクエストをまたいで再利用してよい。
 */
let cachedJwks: { teamDomain: string; fetchedAt: number; keys: JSONWebKeySet } | undefined;

async function getKeySet(teamDomain: string) {
  const now = Date.now();
  const stale =
    !cachedJwks ||
    cachedJwks.teamDomain !== teamDomain ||
    now - cachedJwks.fetchedAt > JWKS_TTL_MS;

  if (stale) {
    const url = `${teamDomain}/cdn-cgi/access/certs`;
    const res = await fetch(url, { cf: { cacheTtl: 600, cacheEverything: true } });
    if (!res.ok) {
      throw new Error(`JWKS fetch failed: ${res.status} ${url}`);
    }
    cachedJwks = {
      teamDomain,
      fetchedAt: now,
      keys: await res.json<JSONWebKeySet>(),
    };
  }

  // 検証キーはリクエストごとに組み立てる（使い回さない）。
  return createLocalJWKSet(cachedJwks!.keys);
}

function normalizeTeamDomain(raw: string): string {
  const domain = raw.trim();
  let end = domain.length;
  while (end > 0 && domain[end - 1] === "/") end--;
  return domain.slice(0, end);
}

/**
 * MODAL_ORIGINS のパース結果。生の文字列をキーにメモ化する。
 *
 * 保持するのはプレーンなオブジェクトだけなので、リクエストをまたいで
 * 再利用してよい（I/O オブジェクトを持ち越せないという Workers の制約は、
 * fetch 由来のストリームやソケットの話であってこれには当たらない）。
 */
let cachedOrigins: { raw: string; map: Map<string, string> } | undefined;

/** MODAL_ORIGINS をパースする。不正なら理由を Error として投げる。 */
function parseOrigins(raw: string): Map<string, string> {
  if (cachedOrigins?.raw === raw) {
    return cachedOrigins.map;
  }

  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    throw new Error("MODAL_ORIGINS is not valid JSON");
  }

  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
    throw new Error("MODAL_ORIGINS must be a JSON object of hostname -> origin");
  }

  const map = new Map<string, string>();
  for (const [hostname, origin] of Object.entries(parsed as Record<string, unknown>)) {
    const rawHost = hostname.trim();
    if (!rawHost) {
      throw new Error("MODAL_ORIGINS contains an empty hostname");
    }

    const host = rawHost.toLowerCase();
    let hostnameUrl: URL;
    try {
      hostnameUrl = new URL(`https://${rawHost}`);
    } catch {
      throw new Error(`MODAL_ORIGINS contains an invalid hostname: ${hostname}`);
    }
    if (
      hostnameUrl.hostname.toLowerCase() !== host ||
      hostnameUrl.host.toLowerCase() !== host ||
      hostnameUrl.pathname !== "/" ||
      hostnameUrl.search ||
      hostnameUrl.hash ||
      hostnameUrl.username ||
      hostnameUrl.password
    ) {
      throw new Error(`MODAL_ORIGINS contains an invalid hostname: ${hostname}`);
    }
    if (map.has(host)) {
      throw new Error(`MODAL_ORIGINS contains a duplicate hostname: ${host}`);
    }

    if (typeof origin !== "string") {
      throw new Error(`MODAL_ORIGINS["${host}"] must be a string`);
    }

    let url: URL;
    try {
      url = new URL(origin.trim());
    } catch {
      throw new Error(`MODAL_ORIGINS["${host}"] is not a valid URL`);
    }
    // http のオリジンへ転送すると Modal-Key / Modal-Secret が平文経路に載る。
    if (url.protocol !== "https:") {
      throw new Error(
        `MODAL_ORIGINS["${host}"] must use https (got ${url.protocol})`
      );
    }

    map.set(host, url.origin);
  }

  if (map.size === 0) {
    throw new Error("MODAL_ORIGINS must contain at least one hostname");
  }

  cachedOrigins = { raw, map };
  return map;
}

function configuredOrigins(env: Env): Map<string, string> {
  const origins = new Map(parseOrigins(env.MODAL_ORIGINS.trim()));
  if (env.MODAL_ADDITIONAL_ORIGINS?.trim()) {
    for (const [host, origin] of parseOrigins(env.MODAL_ADDITIONAL_ORIGINS.trim())) {
      if (origins.has(host)) {
        throw new Error(`Additional origin cannot replace existing hostname: ${host}`);
      }
      origins.set(host, origin);
    }
  }
  if (env.SPLIT_UI_ORIGIN?.trim()) {
    const hosts = parseOrigins(env.SPLIT_UI_ORIGIN.trim());
    if (hosts.size !== 1) throw new Error("Expected one SPLIT_UI_ORIGIN");
    for (const [host, origin] of hosts) {
      if (origins.has(host) && origins.get(host) !== origin) throw new Error("Conflicting split UI origin");
      origins.set(host, origin);
    }
  }
  return origins;
}

function findConfigError(env: Env): string | null {
  const missing = REQUIRED_CONFIG_KEYS.filter((key) => !env[key]?.trim());
  if (missing.length > 0) {
    return `Missing configuration: ${missing.join(", ")}`;
  }

  try {
    configuredOrigins(env);
    credentialOverrides(env);
  } catch (error) {
    return error instanceof Error ? error.message : String(error);
  }

  return null;
}

/**
 * 受け取ったホスト名に対応する Modal のオリジンを返す。
 * マップに無いホスト名では転送しない（fail-closed）。
 */
export function resolveUpstreamOrigin(env: Env, hostname: string): string | null {
  return configuredOrigins(env).get(hostname.toLowerCase()) ?? null;
}

function readCookie(cookieHeader: string | null, name: string): string | null {
  if (!cookieHeader) {
    return null;
  }
  for (const pair of cookieHeader.split(";")) {
    const separator = pair.indexOf("=");
    if (separator === -1) {
      continue;
    }
    if (pair.slice(0, separator).trim() === name) {
      return pair.slice(separator + 1).trim();
    }
  }
  return null;
}

/**
 * Access が発行した JWT を取り出す。
 *
 * ヘッダーは Access がすべてのリクエストに付与する。クッキーはブラウザからの
 * リクエストにのみ含まれるため、フォールバックとして参照する。
 */
function readAccessToken(request: Request): string | null {
  return (
    request.headers.get(ACCESS_JWT_HEADER) ??
    readCookie(request.headers.get("Cookie"), ACCESS_JWT_COOKIE)
  );
}

/**
 * Access の JWT を検証する。
 *
 * この Worker は「すでに公開されているオリジン」の手前に立つため、Access の
 * 迂回を防ぐ責任はオリジン側、つまりこの Worker にある。workers_dev の設定漏れや
 * ルート誤設定があっても、ここで閉じられる。
 *
 * ブラウザの利用者は Access のポリシーで制御する。サービス用トークンは
 * 同じ AUD の別ホストでも有効になり得るため、署名済みの Client ID と宛先を照合する。
 */
async function authenticate(request: Request, env: Env): Promise<{ kind: "browser" | "split-mcp" | "studio-api"; email?: string } | null> {
  const token = readAccessToken(request);
  if (!token) {
    console.warn("Access token not found on request (neither header nor cookie)");
    return null;
  }

  const teamDomain = normalizeTeamDomain(env.TEAM_DOMAIN);
  try {
    const { payload } = await jwtVerify(token, await getKeySet(teamDomain), {
      issuer: teamDomain,
      audience: env.POLICY_AUD.trim(),
      requiredClaims: ["exp", "type"],
    });
    if (payload.type !== "app") return null;
    if (payload.common_name === undefined && typeof payload.sub === "string" && payload.sub.length > 0) {
      return { kind: "browser", email: typeof payload.email === "string" ? payload.email : undefined };
    }
    if (payload.sub !== "" || typeof payload.common_name !== "string" || !payload.common_name) return null;
    if (env.SPLIT_STUDIO_API) {
      let ids: unknown;
      try { ids = JSON.parse(env.SPLIT_STUDIO_API).client_ids; } catch { console.warn("Invalid SPLIT_STUDIO_API configuration"); }
      if (Array.isArray(ids) && ids.includes(payload.common_name)) return { kind: "studio-api" };
    }
    if (!env.SPLIT_MCP_ACCESS) return null;
    let binding;
    try {
      binding = JSON.parse(env.SPLIT_MCP_ACCESS);
    } catch {
      console.warn("Invalid SPLIT_MCP_ACCESS configuration");
      return null;
    }
    const host = new URL(request.url).hostname;
    if (payload.common_name !== binding?.client_id || host !== binding?.hostname ||
        !binding.origin || resolveUpstreamOrigin(env, host) !== binding.origin) return null;
    return { kind: "split-mcp" };
  } catch (error) {
    // 失敗理由を残す。握り潰すと 403 の原因が追えなくなる。
    // トークン本体は出さない。
    console.warn(
      `Access token rejected: ${error instanceof Error ? `${error.name}: ${error.message}` : String(error)}`
    );
    return null;
  }
}

function upstreamUrlFor(requestUrl: URL, modalOrigin: string): URL {
  const upstreamUrl = new URL(modalOrigin);
  upstreamUrl.pathname = requestUrl.pathname;
  upstreamUrl.search = requestUrl.search;
  return upstreamUrl;
}

/**
 * 転送用のヘッダーを組み立てる。
 *
 * Host は Modal がルーティングに使うため、受け取った値を持ち越さず runtime に
 * 決めさせる。Access の JWT はここから先で使わないので落とす。
 */
function credentialOverrides(env: Env): Record<string, { key: string; secret: string }> {
  if (!env.MODAL_PROXY_CREDENTIALS?.trim()) return {};
  let parsed: unknown;
  try {
    parsed = JSON.parse(env.MODAL_PROXY_CREDENTIALS);
  } catch {
    throw new Error("Invalid MODAL_PROXY_CREDENTIALS JSON");
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error("Invalid MODAL_PROXY_CREDENTIALS map");
  }
  for (const [origin, credentials] of Object.entries(parsed)) {
    const url = new URL(origin);
    if (url.protocol !== "https:" || url.origin !== origin || !credentials ||
        typeof credentials.key !== "string" || !credentials.key.trim() ||
        typeof credentials.secret !== "string" || !credentials.secret.trim()) {
      throw new Error("Invalid MODAL_PROXY_CREDENTIALS entry");
    }
  }
  return parsed as Record<string, { key: string; secret: string }>;
}

export function buildUpstreamHeaders(request: Request, env: Env, upstreamOrigin: string, splitMcp = false): Headers {
  const headers = new Headers(request.headers);
  headers.delete("Host");
  headers.delete("X-Split-Remote-Tool");
  headers.delete("X-Split-Browser-Review");
  for (const name of [...headers.keys()]) {
    if (name.toLowerCase().startsWith("cf-access-")) headers.delete(name);
  }
  if (splitMcp) headers.set("X-Modal-Execution-Mode", "split");

  // Access の JWT はクッキーにも入っている。ヘッダーだけ落としても
  // Cookie 経由で ComfyUI へ渡ってしまうため、そちらも取り除く。
  // 他のクッキーは ComfyUI が使う可能性があるので残す。
  const cookie = stripAccessCookie(request.headers.get("Cookie"));
  if (cookie) {
    headers.set("Cookie", cookie);
  } else {
    headers.delete("Cookie");
  }

  // クライアントが偽装したヘッダーがあっても set で上書きされる。
  const credentials = credentialOverrides(env)[upstreamOrigin];
  headers.set("Modal-Key", credentials?.key ?? env.MODAL_KEY);
  headers.set("Modal-Secret", credentials?.secret ?? env.MODAL_SECRET);
  return headers;
}

/** Access 用の Cookie を除き、ComfyUI の Cookie を保持する。 */
function stripAccessCookie(cookieHeader: string | null): string | null {
  if (!cookieHeader) {
    return null;
  }
  const kept = cookieHeader
    .split(";")
    .filter((pair) => {
      const separator = pair.indexOf("=");
      const name = (separator === -1 ? pair : pair.slice(0, separator)).trim();
      return !ACCESS_COOKIES.has(name);
    })
    .map((pair) => pair.trim())
    .filter((pair) => pair.length > 0);

  return kept.length > 0 ? kept.join("; ") : null;
}

function isWebSocketUpgrade(request: Request): boolean {
  return request.headers.get("Upgrade")?.toLowerCase() === "websocket";
}

/**
 * ComfyUI の /ws を素通しする。
 *
 * **upstream のレスポンスをそのまま返すこと。** ここで
 * `new Response(null, { status: 101, webSocket: upstream.webSocket })` と
 * ソケットを取り出して包み直すと、その瞬間から Worker がソケットの保持者になる。
 * stateless Worker はレスポンスを返した時点で実行コンテキストが終わるため、
 * 保持したソケットは破棄され `Error: Network connection lost.` を出して
 * 0.5 秒ほどで切断される。`ctx.waitUntil()` でも延命できない。
 *
 * upstream の Response を素通しすれば Worker は何も保持せず、
 * runtime がブラウザと Modal を直結する。
 */
async function proxyWebSocket(
  request: Request,
  env: Env,
  upstreamUrl: URL,
  splitMcp: boolean
): Promise<Response> {
  const headers = buildUpstreamHeaders(request, env, upstreamUrl.origin, splitMcp);

  // ブラウザのハンドシェイク用ヘッダーは上流へ持ち越さない。
  //
  // workerd は `Upgrade: websocket` を見て**自前で**ハンドシェイクを行う。
  // ブラウザの Sec-WebSocket-Key / Version / Extensions をコピーすると
  // それと衝突し、101 は返るのにフレームが流れないソケットができあがる。
  // Cloudflare の例が `headers: { Upgrade: "websocket" }` だけを渡しているのも同じ理由。
  headers.delete("Sec-WebSocket-Key");
  headers.delete("Sec-WebSocket-Version");
  headers.delete("Sec-WebSocket-Extensions");
  headers.delete("Sec-WebSocket-Accept");
  headers.delete("Connection");
  headers.set("Upgrade", "websocket");

  const upstream = await fetch(
    new Request(upstreamUrl, {
      method: request.method,
      headers,
      // 既定の "follow" だと、Modal が別オリジンへ 3xx を返したときに
      // Modal-Key / Modal-Secret を付けたまま追従してしまう。
      // 3xx はそのままブラウザへ返す。
      redirect: "manual",
    })
  );

  if (!upstream.webSocket) {
    // Modal が 101 を返さなかった場合（Proxy Auth 失敗時の 401 など）。
    console.warn(
      `WebSocket upgrade did not produce a socket: upstream status=${upstream.status}`
    );
  }

  return upstream;
}

/**
 * Location が Modal のホスト名を指す絶対 URL だった場合に、リクエスト元の
 * オリジンへ書き換える。ComfyUI の末尾スラッシュリダイレクト等で
 * .modal.run が露出するのを防ぐ。
 */
function rewriteLocationHeader(
  response: Response,
  modalOrigin: string,
  requestOrigin: string
): Response {
  const location = response.headers.get("Location");
  if (!location) {
    return response;
  }

  let target: URL;
  try {
    // 相対 Location はそのままで問題ないので、絶対 URL のときだけ処理する。
    target = new URL(location);
  } catch {
    return response;
  }

  if (target.origin !== new URL(modalOrigin).origin) {
    return response;
  }

  const rewritten = new URL(requestOrigin);
  rewritten.pathname = target.pathname;
  rewritten.search = target.search;
  rewritten.hash = target.hash;

  const headers = new Headers(response.headers);
  headers.set("Location", rewritten.toString());
  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

/** Calls the split origin with Modal credentials and the MCP markers; never forwards caller headers. */
function splitSender(env: Env, requestUrl: URL, splitOrigin: string) {
  return (path: string, init: RequestInit) => {
    const headers = buildUpstreamHeaders(new Request(requestUrl), env, splitOrigin, true);
    new Headers(init.headers).forEach((v,k)=>headers.set(k,v));
    if (!headers.has("Content-Type")) headers.set("Content-Type","application/json");
    // workerd supports manual/follow. Never follow a Location with Modal credentials.
    return fetch(new Request(splitOrigin + path,{...init,headers,redirect:"manual"}));
  };
}

function textResponse(body: string, status: number): Response {
  return new Response(body, {
    status,
    headers: {
      "Content-Type": "text/plain; charset=utf-8",
      "Cache-Control": "no-store",
    },
  });
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    // 設定に不備がある状態で素通しさせない。HTTP と WebSocket の両経路が
    // この 1 か所を通るので、検証はここだけで足りる。
    const configError = findConfigError(env);
    if (configError) {
      console.error(configError);
      return textResponse("Proxy is not configured.", 500);
    }

    const requestUrl = new URL(request.url);
    const mcpPath = requestUrl.pathname === "/mcp" || requestUrl.pathname.startsWith("/mcp/");
    // Keep the shared split path closed even after its OAuth binding is removed.
    const splitUiHost = env.SPLIT_UI_ORIGIN && parseOrigins(env.SPLIT_UI_ORIGIN.trim()).has(requestUrl.hostname);
    let remoteSplitHost = false;
    if (env.SPLIT_REMOTE_MCP) {
      let cfg;
      try { cfg = JSON.parse(env.SPLIT_REMOTE_MCP); }
      catch {
        if (mcpPath || !resolveUpstreamOrigin(env, requestUrl.hostname)) return textResponse("Invalid MCP binding.", 500);
      }
      const url = requestUrl;
      remoteSplitHost = url.hostname === cfg?.split_hostname;
      if (mcpPath && remoteSplitHost && url.hostname !== cfg.hostname)
        return textResponse("Not found.", 404);
      if (url.hostname === cfg?.hostname && (mcpPath || cfg.hostname !== cfg.split_hostname)) {
        if (url.pathname !== "/mcp" || url.search) return textResponse("Not found.", 404);
        const splitOrigin = resolveUpstreamOrigin(env, cfg.split_hostname);
        if (!splitOrigin || splitOrigin !== cfg.origin || !cfg.audience || cfg.audience === env.POLICY_AUD ||
            !cfg.owner_email) return textResponse("Invalid MCP binding.", 500);
        try {
          const issuer = normalizeTeamDomain(env.TEAM_DOMAIN);
          const token = request.headers.get(ACCESS_JWT_HEADER);
          if (!token) throw new Error();
          const {payload} = await jwtVerify(token, await getKeySet(issuer), {issuer, audience:cfg.audience,
            requiredClaims:["exp","type","sub","email"]});
          if (payload.type !== "app" || !payload.sub || payload.common_name !== undefined ||
              typeof payload.email !== "string" || payload.email.toLowerCase() !== cfg.owner_email.toLowerCase()) throw new Error();
        } catch { return textResponse("MCP Access authentication required.",403); }
        let media,delivery;
        try { if (env.SPLIT_MEDIA_ORIGIN) media=mediaSender(env.SPLIT_MEDIA_ORIGIN,cfg.split_hostname,
          buildUpstreamHeaders(new Request(url),env,splitOrigin)); }
        catch {return textResponse("Invalid saved-media binding.",500);}
        try {if(env.MEDIA_DELIVERY!==undefined) delivery=new MediaDelivery(env.MEDIA_DELIVERY,undefined,env.MEDIA_DELIVERY_LINK_BASE,env.MEDIA_DELIVERY_API_ORIGIN);}
        catch {delivery=null;console.warn("Invalid media delivery binding. Media playback disabled.");}
        // Build from zero: never forward a user JWT, cookie, or arbitrary header.
        return remoteMcp(request, splitSender(env, url, splitOrigin), "https://" + cfg.split_hostname,
          env.SPLIT_ATTACHMENT_BLOB_HOSTS,media,delivery);
      }
    }
    if (mcpPath && splitUiHost) return textResponse("Not found.", 404);

    const identity = await authenticate(request, env);
    if (!identity) {
      return textResponse("Cloudflare Access authentication required.", 403);
    }

    const modalOrigin = resolveUpstreamOrigin(env, requestUrl.hostname);
    if (!modalOrigin) {
      // Custom Domain は明示的に割り当てるものなので、ここに来るのは
      // MODAL_ORIGINS への追加漏れを意味する。転送せずに落とす。
      console.error(`No upstream configured for hostname: ${requestUrl.hostname}`);
      return textResponse("Proxy is not configured for this hostname.", 500);
    }

    // A Studio service token reaches the dedicated generation API on the split host and nothing else.
    const studioApiPath = requestUrl.pathname.startsWith(STUDIO_API);
    if (identity.kind === "studio-api" && !(remoteSplitHost && studioApiPath))
      return textResponse("Cloudflare Access authentication required.", 403);
    if (remoteSplitHost && (requestUrl.pathname === "/studio" || requestUrl.pathname.startsWith("/studio/"))) {
      let cfg;
      try { cfg=JSON.parse(env.SPLIT_REMOTE_MCP!); } catch { return textResponse("Invalid MCP binding.",500); }
      if (cfg.origin !== modalOrigin || typeof cfg.owner_email !== "string") return textResponse("Invalid MCP binding.",500);
      const owner = identity.kind==="browser" && !!identity.email && identity.email.toLowerCase()===cfg.owner_email.toLowerCase();
      if (!owner && identity.kind!=="studio-api") return textResponse("Studio is limited to the owner.",403);
      // Browser cookies ride along on cross-site requests; only same-origin pages may change state.
      if (owner && !["GET","HEAD"].includes(request.method) && request.headers.get("Origin") !== requestUrl.origin)
        return textResponse("Invalid origin.",403);
      // Reserve the former UI paths so they never fall through to the ComfyUI proxy.
      if (!studioApiPath) return textResponse("Not found.",404);
      if (!owner && /^(models|projects|library|sources|inputs\/scenes)(\/|$)/.test(requestUrl.pathname.slice(STUDIO_API.length))) return textResponse("Studio is limited to the owner.",403);
      if (requestUrl.pathname.startsWith(STUDIO_API+"media")) {
        if (!owner) return textResponse("Studio is limited to the owner.",403);
        try {
          const delivery = env.MEDIA_DELIVERY ? new MediaDelivery(env.MEDIA_DELIVERY,undefined,undefined,env.MEDIA_DELIVERY_API_ORIGIN) : undefined;
          return await studioMedia(request,delivery);
        } catch {
          return Response.json({error:"Mediaから作品を取得できません。"}, {status:502});
        }
      }
      let media;
      try { if (env.SPLIT_MEDIA_ORIGIN) media=mediaSender(env.SPLIT_MEDIA_ORIGIN,cfg.split_hostname,
        buildUpstreamHeaders(new Request(requestUrl),env,modalOrigin)); }
      catch {return textResponse("Invalid saved-media binding.",500);}
      return studioApi(request, splitSender(env, requestUrl, modalOrigin), media, requestUrl.origin,
        env.AI && env.AI_BUDGET ? {ai:env.AI, budget:env.AI_BUDGET.getByName("daily")} : undefined);
    }

    if (/^\/mcp-approvals(?:\/|$)/.test(requestUrl.pathname)) {
      let cfg;
      try { cfg=JSON.parse(env.SPLIT_REMOTE_MCP || "{}"); } catch { return textResponse("Invalid MCP binding.",500); }
      const owner=identity.kind==="browser" && !!identity.email && typeof cfg.owner_email==="string" &&
        identity.email.toLowerCase()===cfg.owner_email.toLowerCase() && requestUrl.hostname===cfg.split_hostname &&
        cfg.origin===modalOrigin && !!cfg.audience && cfg.audience!==env.POLICY_AUD.trim();
      return browserReview(request,owner,modalOrigin,buildUpstreamHeaders(new Request(requestUrl),env,modalOrigin));
    }
    if (identity.kind==="split-mcp")
      return textResponse("Local MCP service access was retired. Use HTTPS /mcp with OAuth.",410);

    // Access returns from a different site. Start a same-origin navigation to
    // the UI so ComfyUI can retain its cross-site checks on every request.
    if ((splitUiHost || remoteSplitHost) && identity.kind === "browser" && request.method === "GET" &&
        (requestUrl.pathname === "/" || requestUrl.pathname === "/index.html") &&
        request.headers.get("Sec-Fetch-Site") === "cross-site" &&
        request.headers.get("Sec-Fetch-Mode") === "navigate" &&
        request.headers.get("Sec-Fetch-Dest") === "document") {
      const target = (requestUrl.pathname + requestUrl.search).replaceAll("&", "&amp;").replaceAll('"', "&quot;");
      return new Response(`<!doctype html><html lang="ja"><meta charset="utf-8">
<title>ComfyUI</title><meta http-equiv="refresh" content="0;url=${target}">
<a href="${target}">ComfyUI を開く</a></html>`, {headers: {
        "Content-Type": "text/html; charset=utf-8",
        "Cache-Control": "private, no-store",
        "Vary": "Sec-Fetch-Site, Sec-Fetch-Mode, Sec-Fetch-Dest",
        "Content-Security-Policy": "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
      }});
    }

    let mediaHost=false;
    if(env.SPLIT_MEDIA_ORIGIN){
      try { mediaHost=JSON.parse(env.SPLIT_MEDIA_ORIGIN).hostname===requestUrl.hostname; }
      catch { return textResponse("Invalid saved-media binding.",500); }
    }

    const pinned = requestUrl.pathname === "/api/view" && ["GET","HEAD"].includes(request.method)
      ? requestUrl.searchParams.get("split_review_version") : null;
    if (pinned !== null) {
      if (!strongVideoVersion(pinned)) return new Response(null,{status:400});
      requestUrl.searchParams.delete("split_review_version");
    }
    function checkedVideo(response:Response):Response {
      if (pinned === null || response.status >= 400) return response;
      if ((response.status === 200 || response.status === 206 || response.status === 304) && response.headers.get("ETag") === pinned) return response;
      void response.body?.cancel();
      return new Response(null,{status:409,headers:{"Cache-Control":"no-store"}});
    }

    if ((splitUiHost || mediaHost) && identity.kind === "browser") {
      const page = mediaDocument(request);
      if (page) return page;
      if (env.SPLIT_MEDIA_ORIGIN && savedOutputRequest(request)) {
        try {
          const send=mediaSender(env.SPLIT_MEDIA_ORIGIN,requestUrl.hostname,
            buildUpstreamHeaders(new Request(requestUrl),env,modalOrigin));
          return checkedVideo(await send(requestUrl.pathname+requestUrl.search,{method:request.method,
            headers:request.headers,signal:request.signal}));
        } catch {return textResponse("Saved-media delivery is unavailable. Retry the read.",503);}
      }
    }

    if (env.SPLIT_ADMIN_GUIS && env.SPLIT_UI_ORIGIN) {
      const gui = await splitGui(request, env.SPLIT_ADMIN_GUIS,
        parseOrigins(env.SPLIT_UI_ORIGIN).get(requestUrl.hostname) === modalOrigin, identity.email, env.ASSET_MANAGER_UI);
      if (gui) return gui;
    }

    const upstreamUrl = upstreamUrlFor(requestUrl, modalOrigin);

    if (isWebSocketUpgrade(request)) {
      return proxyWebSocket(request, env, upstreamUrl, false);
    }

    const upstream = await fetch(
      new Request(upstreamUrl, {
        method: request.method,
        headers: buildUpstreamHeaders(request, env, upstreamUrl.origin, false),
        body: request.body,
        ...(request.body ? {duplex:"half"} : {}),
        redirect: "manual",
      })
    );

    return checkedVideo(rewriteLocationHeader(upstream, modalOrigin, requestUrl.origin));
  },
} satisfies ExportedHandler<Env>;

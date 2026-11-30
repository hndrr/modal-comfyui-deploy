// Keep ComfyUI-specific workflow APIs in one place for compatibility updates.
import { app } from "../../scripts/app.js";
import { ComfyButton } from "../../scripts/ui/components/button.js";
import { api } from "../../scripts/api.js";
export { app };

export function showWorkflowWarnings() {
  const fetchApi = api.fetchApi;
  api.fetchApi = async function (route, options) {
    const response = await fetchApi.call(this, route, options);
    const missing = response.headers?.get("X-Split-Missing-Nodes");
    if (response.ok && missing) {
      app.extensionManager?.toast?.add({severity: "warn", summary: "下書きとして保存しました",
        detail: "不足ノード: " + JSON.parse(missing).join(", "), life: 8000});
    }
    return response;
  };
}

// Detach before closing, as in ComfyUI's replaceSocket. Its close handler
// only reconnects the socket that still owns api.socket.
export function pauseConnection() {
  const socket = api.socket;
  if (!socket || typeof api.reconnectSocket !== "function") return null;
  api.socket = null;
  socket.close();

  // Optional panels and ComfyUI's HTTP fallback can poll independently of us.
  const fetchApi = api.fetchApi;
  api.fetchApi = function (route, options) {
    if (["GET", "HEAD"].includes((options?.method || "GET").toUpperCase())) {
      return Promise.reject(new DOMException("ComfyUI tab is idle", "AbortError"));
    }
    return fetchApi.call(this, route, options);
  };
  return async () => {
    // ComfyUI's HTTP fallback starts an interval with no cancellation handle.
    // The idle dialog owns retries until this handshake succeeds.
    const pollQueue = api._pollQueue;
    api._pollQueue = () => {};
    let next;
    try {
      await api.reconnectSocket();
      next = api.socket;
      if (next.readyState !== WebSocket.OPEN) {
        await new Promise((resolve, reject) => {
          const timeout = AbortSignal.timeout(20000);
          next.addEventListener("open", resolve, { once: true, signal: timeout });
          next.addEventListener("close", reject, { once: true, signal: timeout });
          timeout.addEventListener("abort", reject, { once: true });
        });
      }
    } catch (error) {
      if (api.socket === next) api.socket = null;
      next?.close();
      throw error;
    } finally {
      api._pollQueue = pollQueue;
    }
    api.fetchApi = fetchApi;
    api.dispatchCustomEvent("reconnected");
  };
}
export async function saveWorkflow() {
  if (!app.graph?.serialize || !api.storeUserData) {
    throw new Error("このComfyUIではワークフロー保存APIを利用できません。モード切替を中止しました。");
  }
  const graph = app.graph.serialize();
  await api.storeUserData(`workflows/modal-mode-switch-${Date.now()}.json`, graph);
  return graph;
}
export async function restoreWorkflow(graph) {
  if (!app.loadGraphData) throw new Error("ワークフロー復元APIを利用できません。");
  await app.loadGraphData(graph);
}

export function registerGpuSidebar(render) {
  if (!app.extensionManager?.registerSidebarTab) {
    throw new Error("GPU表示にはサイドバー拡張APIに対応したComfyUIが必要です。");
  }
  app.extensionManager.registerSidebarTab({
    id: "modal-gpu", icon: "pi pi-server", title: "GPU", tooltip: "GPUの稼働状態",
    type: "custom", render
  });
}

// Native menu group participates in ComfyUI layout; no canvas overlay or selectors.
export function registerGpuIndicator() {
  if (!app.menu?.element?.append || !app.extensionManager?.command?.execute) {
    throw new Error("GPUの常時表示にはツールバー拡張APIに対応したComfyUIが必要です。");
  }
  const indicator = new ComfyButton({
    content: "GPU(?)", tooltip: "GPUの稼働状態を確認中",
    action: () => app.extensionManager.command.execute("Workspace.ToggleSidebarTab.modal-gpu")
  });
  indicator.element.classList.add("modal-gpu-indicator");
  // A separate sibling of the existing groups avoids a shared button background.
  app.menu.element.append(indicator.element);
  return (count, detail, state) => {
    indicator.content = `GPU(${count})`;
    indicator.tooltip = `${detail} クリックで詳細を表示`;
    indicator.element.dataset.state = state;
  };
}

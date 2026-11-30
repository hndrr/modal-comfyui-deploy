const reviewResult = mountReview(player, id => document.getElementById(id), (...args) => request(...args), () => initialized, () => serverTools);


const unverifiedReviewSources = new Set();
const seenReviewOpens = new Set();
let replacedReviewKey;

function reviewPlaybackKey(info) {
  const source = videoKey(info);
  if (source === replacedReviewKey) return;
  const id = info.review_open_id;
  // After a failed check, only a new verified tool invocation can reopen this source.
  if (unverifiedReviewSources.has(source) && (!id || (seenReviewOpens.has(id) && current?.review_open_id !== id))) return;
  if (id) seenReviewOpens.add(id);
  // A recheck can be delivered as another tool result for the video already playing.
  return source;
}

// The media element hides HTTP status codes. Recheck the selected original through Split's authenticated MCP route.
async function reviewPlaybackError(info, run) {
  const root = document.getElementById("rl");
  root.inert = true;
  label.textContent = "動画の版を確認中…";
  const name = "open_split_video_review";
  const args = {
    prompt_id: info.prompt_id,
    ...(info.output_index === undefined ? { index: info.index ?? 0 } : { output_index: info.output_index }),
  };
  let latest;
  try {
    const result = serverTools || !window.openai?.callTool
      ? await request("tools/call", { name, arguments: args })
      : await window.openai.callTool(name, args);
    if (!result?.isError) latest = result?.structuredContent;
  } catch {
    // A host or Split connection failure cannot establish whether the video changed.
  }
  if (run !== version) return;
  if (latest?.prompt_id === info.prompt_id && latest.url && latest.etag) {
    if (latest.url === info.url && latest.etag === info.etag) {
      root.inert = false;
      label.textContent = "動画を再生できません。保存ページで開いてください。";
      return;
    }
    // Ignore host notifications that replay the obsolete tool result.
    replacedReviewKey = videoKey(info);
    label.textContent = "動画の版が変わりました。赤入れを開き直してください。";
  } else {
    unverifiedReviewSources.add(videoKey(info));
    label.textContent = "動画の版を確認できません。赤入れを開き直してください。";
  }
  clearVideo();
  reviewResult(null, {});
}

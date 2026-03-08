export function isPanoramaPreviewNodeName(nameRaw) {
  const name = String(nameRaw || "").trim();
  if (!name) return false;

  if (name === "TY360Preview" || name === "TY360 Preview") return true;

  return /^ty360[\s_]*preview(?:\s*\(node\s*2\.0\)|_legacy)?$/i.test(name);
}


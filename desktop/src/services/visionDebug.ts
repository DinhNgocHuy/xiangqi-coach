// Opt-in debug capture of failing recognition frames (backend GET/PUT /vision/debug).
import type { VisionDebugStatus } from "../types/api";

export const DEBUG_REFRESH_MS = 5000; // status refresh while capture is on (auto-tracking saves at most ~1 frame / 2 s)

/** "Đã lưu 3 ảnh lỗi (1,2 MB)": Vietnamese decimal comma, one decimal. */
export function debugSummary(s: Pick<VisionDebugStatus, "count" | "bytes">): string {
  const mb = (s.bytes / (1024 * 1024)).toFixed(1).replace(".", ",");
  return `Đã lưu ${s.count} ảnh lỗi (${mb} MB)`;
}

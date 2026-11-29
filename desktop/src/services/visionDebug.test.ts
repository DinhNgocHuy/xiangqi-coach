import { afterEach, describe, expect, it, vi } from "vitest";
import { BACKEND_URL, api } from "./backend";
import { debugSummary } from "./visionDebug";

const status = { enabled: true, dir: "/data/vision_debug", count: 2, bytes: 3 * 1024 * 1024 };
const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });

describe("vision debug capture", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("formats the saved count and size", () => {
    expect(debugSummary({ count: 0, bytes: 0 })).toBe("Đã lưu 0 ảnh lỗi (0,0 MB)");
    expect(debugSummary({ count: 3, bytes: 1.25 * 1024 * 1024 })).toBe("Đã lưu 3 ảnh lỗi (1,3 MB)");
  });

  it("gets, sets and clears through /vision/debug", async () => {
    const fetch = vi.fn().mockImplementation(() => Promise.resolve(json(status)));
    vi.stubGlobal("fetch", fetch);
    expect(await api.getVisionDebug()).toEqual(status);
    await api.setVisionDebug(false);
    await api.clearVisionDebug();
    const [getUrl, get] = fetch.mock.calls[0];
    expect(getUrl).toBe(`${BACKEND_URL}/vision/debug`);
    expect(get).toMatchObject({ method: "GET", headers: {} });
    const [putUrl, put] = fetch.mock.calls[1];
    expect(putUrl).toBe(`${BACKEND_URL}/vision/debug`);
    expect(put).toMatchObject({ method: "PUT", headers: { "X-XQC-Client": "1", "Content-Type": "application/json" }, body: '{"enabled":false}' });
    const [delUrl, del] = fetch.mock.calls[2];
    expect(delUrl).toBe(`${BACKEND_URL}/vision/debug/files`);
    expect(del).toMatchObject({ method: "DELETE", headers: { "X-XQC-Client": "1" } });
  });

  it("marks automatic calibration attempts as probes", async () => {
    const fetch = vi.fn().mockImplementation(() => Promise.resolve(json({})));
    vi.stubGlobal("fetch", fetch);
    const png = new Blob(["x"], { type: "image/png" });
    await api.calibrate(png);
    await api.calibrate(png, undefined, true);
    expect(fetch.mock.calls[0][0]).toBe(`${BACKEND_URL}/vision/calibrate`);
    expect(fetch.mock.calls[1][0]).toBe(`${BACKEND_URL}/vision/calibrate?probe=true`);
    expect(fetch.mock.calls[1][1]).toMatchObject({ method: "POST", headers: { "Content-Type": "image/png" } });
  });
});

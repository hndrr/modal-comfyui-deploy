import assert from "node:assert/strict";
import {test} from "node:test";
import {spectralOption, spectralSettings} from "../dashboard/spectral.ts";

test("manual stages require a known step count and pixel stages need explicit output dimensions", () => {
  const pixels = spectralSettings("fixed:20x32@0,30x52@2");
  const scale = spectralSettings("fixed:0.65@0,1@2");
  assert.match(spectralOption(pixels, 6, "0.92mp").error, /倍率/);
  assert.equal(spectralOption(scale, 6, "0.92mp").value, "fixed:0.65@0,1@2");
  assert.equal(spectralOption(pixels, 6, "832x480").value, "fixed:20x32@0,30x52@2");
  assert.match(spectralOption(scale, undefined, "832x480").error, /ステップ/);
  assert.equal(spectralOption(spectralSettings("on"), undefined, "0.92mp").value, "on");
});

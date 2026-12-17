/**
 * Real (unmocked) Opus check: Raw PCM -> createAudioResource must produce
 * Opus packets using only installed deps (opusscript, no native ABI match).
 */

import { expect, mock, test } from "bun:test";
import { PassThrough } from "node:stream";
import { createAudioResource, StreamType } from "@discordjs/voice";

test("createAudioResource encodes Raw PCM to Opus packets", async () => {
  mock.restore(); // other suites spy on createAudioResource
  const pcm = new PassThrough();
  const resource = createAudioResource(pcm, { inlineVolume: true, inputType: StreamType.Raw });
  pcm.end(Buffer.alloc(3840 * 5)); // 5 x 20ms of 48kHz stereo s16le silence

  const packets: Buffer[] = [];
  for (let i = 0; i < 5; i++) {
    await new Promise((r) => setTimeout(r, 20));
    const p = resource.read();
    if (p) packets.push(p);
  }
  expect(packets.length).toBeGreaterThan(0);
  expect(packets.every((p) => p.length > 0 && p.length < 3840)).toBe(true);
});

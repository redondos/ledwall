# USB bridge: wire protocol and performance

## Wire protocol (bridge → device)

```
A5 5A C3 3C <len_lo> <len_hi> <~len_lo> <~len_hi> <payload>
```

The 8-byte header is self-validating (4-byte magic + length + length
complement), so payload bytes that happen to contain the magic can never be
mistaken for a frame boundary. Payload: `4096` bytes = 64×32 pixels, RGB565
**little-endian**, row-major, top-left first — exactly the native
`rgbmatrix.RGBMatrix` framebuffer layout, so the device does a single C-level
copy per frame. After any stream interruption the device rescans for a valid
header at C speed (`bytes.find`), costing at most one frame; the bridge also
sends an 8 KB zero preamble on connect so a device stuck mid-frame always
realigns. Frames with valid headers but unsupported lengths are skipped.

OPC input accepted by the bridge (`SET_PIXEL_COLORS`, command 0, any channel):

| Pixels | Interpreted as | Action |
|---|---|---|
| 2048 | 64×32 | native |
| 512 | 32×16 | 2× upscale (free-license default) |
| 128 | 16×8 | 4× upscale |

Other sizes are dropped and reported in the bridge stats line.

## Performance (measured 2026-08-15)

- Device blit + refresh sustains **50 fps** (USB CDC ~205 KB/s) with zero drops.
- At the 30 fps fixture cap: bridge in=out ≈ 27–30 fps, device matches, 0 drops.
- Chromatik itself is usually the ceiling, not the link: with the six-channel
  project it delivered ~23 fps (bridge `in` == `out`, device `rx 23 fps`) against
  the fixture's 30 fps setting. If you want more, raise the fixture's `fps`
  parameter and watch Chromatik's CPU load — the link measured 50 fps.
- Reader/writer decoupling: if a sender outruns the device, the bridge drops
  to the latest frame (realtime semantics) — senders are never back-pressured,
  the board can never be flooded.

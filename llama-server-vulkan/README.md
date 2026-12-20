# llama-server-vulkan

llama.cpp's Vulkan server with two changes for Intel Arc Alchemist (A-series, DG2) cards:

1. **`intel-alchemist-coopmat.patch`** adds Alchemist discrete-GPU (Mesa) changes on
   top of upstream. Matrix cores themselves are upstream since ggml-org/llama.cpp#32706
   (16x16-per-subgroup tiles at SIMD8, int8 dot-product pipelines kept for quantized
   types). The patch carries the rest:
   - Intel's Xe flash-attention shader (`flash_attn_prefill.comp`, already written for
     Xe1's 8x8x16 matrix shape) is allowed on Alchemist discrete GPUs too. Upstream only
     enables it on integrated Xe1. It is used for prefill only (its decode shader is
     slower here than the scalar one), and also for mask-less prefill such as vision
     encoders, which otherwise fall back to the scalar shader because upstream's
     coopmat1 flash attention needs a 16x16x16 shape. `GGML_VK_DISABLE_XE_FA_DGPU=1`
     turns it off at runtime. For 65-256 dim heads it steps 16 KV rows at a time
     instead of 32 (32 spills ~175 registers; 16 is 20-28% faster at head size 128).
   - Q4_K and Q6_K prompt matmuls use dedicated int8 DPAS shaders (`mul_mmq_xe1.comp`,
     `mul_mmq_xe1_q6k.comp`): a 64x64 tile at subgroup size 8, sub-block scales applied
     to each 8x8x32 DPAS result, no register spills. `GGML_VK_XE1_DPAS=0` falls back to
     the integer dot-product path; `GGML_VK_XE1_DPAS_NO_Q6K=1` does so for Q6_K only.
   - Flash attention decode splits the KV range across 4x the shader-core count instead
     of 2x. Decode over a 5.8k-token context (ten 480p frames) is 4% faster per token.

   Three earlier changes were dropped on 2026-12-20 after measuring each one on current
   llama.cpp (see Measurements): 128-thread RMS norm workgroups (a workaround for Mesa
   register spills, Mesa issue 16468), matmul + bias fusion for the vision encoder
   (50 ms of 2.9 s), and Q6_K mat-vec at subgroup size 32. Without them generation is
   1.5% faster and prompts are unchanged.
2. **Mesa from the [kisak PPA](https://launchpad.net/~kisak/+archive/ubuntu/kisak-mesa)**
   instead of Ubuntu 26.04's.

Published as `ghcr.io/bmrowe/llama-server-vulkan-unraid:latest` by
`.github/workflows/build-llama-server-vulkan.yml`. It checks daily and rebuilds only
when the official `server-vulkan` image moves to a new llama.cpp commit, kisak
publishes a new Mesa, or the patch changes. It builds the same commit as the
official image, so a build that upstream got through is known to compile. If the
patch stops applying, the build fails and `:latest` stays on the last good image.

## Measurements (Arc A380, Qwen3-VL-4B Q4_K_M + mmproj F16, flash attention, f16 KV)

Per-change audit, 2026-12-20 (llama.cpp 3e09b63, kisak Mesa 26.3.2, `test/bench-server.py`,
medians of 8 runs, nothing else on the GPU; the repeat runs of a setup agreed within 0.3%):

| Setup | Images + prompt | 1562-token text prompt | Generation @1562 | Generation @5800 |
|---|---|---|---|---|
| Upstream | 4104 ms | 5332 ms | 34.33 t/s | 27.12 t/s |
| Previous patch (all changes) | 2903 ms | 3102 ms | 34.11 t/s | 27.49 t/s |
| Previous patch, Xe FA off | 3716 ms | 4599 ms | 34.14 t/s | 27.51 t/s |
| Previous patch, DPAS shaders off | 3320 ms | 3873 ms | 34.13 t/s | 27.52 t/s |
| Previous patch, Q6_K DPAS off | 3075 ms | 3369 ms | 34.11 t/s | 27.47 t/s |
| Previous patch, bias fusion off | 2950 ms | 3101 ms | 34.10 t/s | 27.47 t/s |
| Current patch without the decode split | 2915 ms | 3115 ms | 34.14 t/s | 26.98 t/s |
| **Current patch** | **2908 ms** | **3116 ms** | **34.64 t/s** | **27.87 t/s** |

Xe flash attention carries about two thirds of the prompt gain and the DPAS shaders
the rest. `test-backend-ops` on the A380 with the current patch: MUL_MAT 3056/3056,
MUL_MAT_ID 1780/1780, FLASH_ATTN_EXT 6355/6355, MUL_MAT_ADD 195/195.

Earlier measurements:

`llama bench` pp768/tg64, tokens/s:

| Setup | Prompt | Generation |
|---|---|---|
| Ubuntu Mesa 26.0.8, matrix cores off | 364 | 27.1 |
| kisak Mesa 26.2.7, matrix cores off | 370 | 33.2 |
| kisak Mesa, matrix cores on, upstream Xe1 tiles | 133 | 34.3 |
| kisak Mesa, matrix cores on, this patch | 377 | 34.8 |

Server request with three 500x500 images (image encoding + prompt, median):
5.29 s with matrix cores off, 3.80 s with this patch. The gain comes from the F16
vision encoder; quantized matmul only ties the integer dot-product path.
With the Xe flash-attention change on top: 3.34 s (3.88-4.05 s without it, same
session), generation unchanged; descriptions of four real camera snapshots match the
version without it. `test-backend-ops -o FLASH_ATTN_EXT` passes every case at head
sizes 64 and 128 and every mask-less case; the only failures are small precision
misses (0.0006-0.0028 vs 0.0005) in the Xe decode shader at head sizes 192-512,
which this patch does not use on discrete Alchemist.

Int8 DPAS shaders, RMS norm (since dropped) and flash-attention step (llama.cpp efa8709c5, kisak Mesa
26.3.1), against the integer dot-product path, 12 server runs each with nothing else
on the server: 1562-token text prompt 4131 -> 3497 ms (-15%), three images + prompt
3.49 -> 3.18 s (-9%) from the DPAS shaders; the RMS norm and flash-attention changes
took the text prompt a further 4196 -> 3847 ms (-8%, 24 runs each, busier GPU).
Generation is unchanged. Q4_K 4096x512x14336: 15.9 -> 12.2 ms; Q6_K ffn_down 11.3 ->
7.3 ms. Quality against the CPU backend over 24x512 tokens: KL divergence 0.00432
(integer dot-product path 0.00446), top-1 agreement 96.99% (96.96%).

`test-backend-ops` on the A380 (llama.cpp d3c3e242c, kisak Mesa 26.2.7): MUL_MAT and
MUL_MAT_ID pass 3762/3762. MUL_MAT perf against matrix cores off, 241 shapes: n=1-8
median 1.00x (min 0.87x), n=9-64 median 1.01x (min 0.97x), n>=128 geomean 1.72x
(min 0.98x, max 4.31x; f16 3.5x, bf16 3.0x, quantized types 0.98-1.06x).

Per-shader spill counts came from `INTEL_DEBUG=cs` with `MESA_SHADER_CACHE_DISABLE=true`.
`test/` holds the test-only patch used to find the tiles (env and file overrides).
`test/bench-server.py <url>` repeats the server measurements in the audit table against
a running llama-server (three 500x500 images + prompt, a 1562-token text prompt, and
generation after 1562 and 5800 tokens). On llama.cpp 0e66cad with the previous patch,
12 runs on an idle server: images + prompt 3247 ms, text prompt 3421 ms.

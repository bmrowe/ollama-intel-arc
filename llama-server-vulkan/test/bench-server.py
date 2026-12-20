#!/usr/bin/env python3
"""Prompt-processing and generation benchmark for a running llama-server with a vision model.

Repeats four requests and reports medians:
  images: three generated 500x500 images + a short prompt, 1 generated token
          (image encoding + prompt; server prompt_ms and wall clock)
  text:   a 1562-token text prompt, 1 generated token (server prompt_ms)
  gen:    the same text prompt, 128 generated tokens (server predicted_per_second)
  gen@5800: a 5800-token text prompt, 64 generated tokens (decode over a long KV)

The last line (JSON ...) holds the medians and every run's values.

The prompt cache is off for every request, and each request waits for an idle
slot, so other traffic queues behind a run instead of being timed with it (the
time spent waiting is reported). The first request after a server start is
slower while shaders compile; do one warm-up run (`-n 1`) after a restart.

Image cost depends on resolution, not content, so the images are generated:
Qwen3-VL-4B makes 792 prompt tokens of the three 500x500 images plus the prompt.

Usage: bench-server.py http://<host>:<port> [-n RUNS]

Uses curl rather than urllib: macOS Local Network privacy can block the Python
binary from LAN sockets while curl is allowed.
"""
import argparse, base64, json, statistics, struct, subprocess, sys, time, zlib


def post(url, body):
    t0 = time.monotonic()
    r = subprocess.run(["curl", "-sf", "-m", "180", url, "-H", "Content-Type: application/json",
                        "--data-binary", "@-"], input=json.dumps(body), capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"request to {url} failed (curl exit {r.returncode})")
    return time.monotonic() - t0, json.loads(r.stdout)


def wait_idle(base):
    waited = 0.0
    while True:
        r = subprocess.run(["curl", "-sf", "-m", "5", base + "/slots"], capture_output=True, text=True)
        if r.returncode or not any(s.get("is_processing") for s in json.loads(r.stdout)):
            return waited
        time.sleep(0.5)
        waited += 0.5


def png(seed, w=500, h=500):
    """A deterministic RGB test image: gradients plus a few blocks."""
    rows = []
    for y in range(h):
        row = bytearray(b"\x00")
        for x in range(w):
            block = ((x // 50) + (y // 50) + seed) % 3 == 0
            row += bytes(((x * 255 // w + seed * 80) % 256, (y * 255 // h) % 256, 200 if block else (x ^ y) % 256))
        rows.append(bytes(row))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b""))


def text_prompt(base, n_tokens=1562):
    sentence = ("the camera watched the driveway while a delivery van stopped near the curb and a person "
                "walked toward the front door carrying a package before returning to the street. ")
    words = (sentence * 300).split()
    lo, hi = 0, len(words)
    while lo < hi:  # most words that still fit in n_tokens
        mid = (lo + hi + 1) // 2
        _, tok = post(base + "/tokenize", {"content": " ".join(words[:mid])})
        if len(tok["tokens"]) <= n_tokens:
            lo = mid
        else:
            hi = mid - 1
    return " ".join(words[:lo])


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("url", help="llama-server base URL, e.g. http://localhost:8080")
    ap.add_argument("-n", "--runs", type=int, default=12)
    a = ap.parse_args()
    base = a.url.rstrip("/")

    images = [base64.b64encode(png(s)).decode() for s in range(3)]
    img_body = {"max_tokens": 1, "cache_prompt": False, "temperature": 0, "messages": [{"role": "user", "content":
                [{"type": "text", "text": "Describe what is happening across these three camera frames."}] +
                [{"type": "image_url", "image_url": {"url": "data:image/png;base64," + b}} for b in images]}]}
    prompt = text_prompt(base)
    long_prompt = text_prompt(base, 5800)
    _, tok = post(base + "/tokenize", {"content": prompt, "add_special": True})
    print(f"text prompt: {len(tok['tokens'])} tokens", flush=True)

    img_wall, img_ms, txt_ms, gen_tps, long_gen_tps, waited = [], [], [], [], [], 0.0
    for i in range(a.runs):
        waited += wait_idle(base)
        wall, r = post(base + "/v1/chat/completions", img_body)
        t = r["timings"]
        img_wall.append(wall)
        img_ms.append(t["prompt_ms"])
        waited += wait_idle(base)
        _, r = post(base + "/completion", {"prompt": prompt, "n_predict": 1, "cache_prompt": False, "temperature": 0})
        tt = r["timings"]
        txt_ms.append(tt["prompt_ms"])
        waited += wait_idle(base)
        _, r = post(base + "/completion", {"prompt": prompt, "n_predict": 128, "cache_prompt": False,
                                           "temperature": 0, "ignore_eos": True})
        gen_tps.append(r["timings"]["predicted_per_second"])
        waited += wait_idle(base)
        _, r = post(base + "/completion", {"prompt": long_prompt, "n_predict": 64, "cache_prompt": False,
                                           "temperature": 0, "ignore_eos": True})
        long_gen_tps.append(r["timings"]["predicted_per_second"])
        lp_n = r["timings"]["prompt_n"]
        print(f"run {i + 1:2d}: images {wall:.2f} s wall, prompt_ms {t['prompt_ms']:.0f} (n={t['prompt_n']}) | "
              f"text prompt_ms {tt['prompt_ms']:.0f} (n={tt['prompt_n']}) | gen {gen_tps[-1]:.1f} t/s | gen@{lp_n} {long_gen_tps[-1]:.1f} t/s", flush=True)

    med = statistics.median
    print(f"\nimages + prompt: median {med(img_ms):.0f} ms server, {med(img_wall):.2f} s wall "
          f"(wall {min(img_wall):.2f}-{max(img_wall):.2f})")
    print(f"text prompt:     median {med(txt_ms):.0f} ms ({min(txt_ms):.0f}-{max(txt_ms):.0f})")
    print(f"generation:      median {med(gen_tps):.2f} t/s after 1562 tokens ({min(gen_tps):.2f}-{max(gen_tps):.2f})")
    print(f"generation:      median {med(long_gen_tps):.2f} t/s after {lp_n} tokens ({min(long_gen_tps):.2f}-{max(long_gen_tps):.2f})")
    print(f"waited {waited:.1f} s for a busy slot")
    print("JSON " + json.dumps({"img_ms": med(img_ms), "txt_ms": med(txt_ms), "gen": med(gen_tps), "gen_long": med(long_gen_tps),
                               "img_ms_all": img_ms, "txt_ms_all": txt_ms, "gen_all": gen_tps, "gen_long_all": long_gen_tps}))


if __name__ == "__main__":
    main()

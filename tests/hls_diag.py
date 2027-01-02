"""diag: live switching, per switch the audio bytes every 0.5 s and the requests"""
import sys, tempfile, time
from pathlib import Path
import hls_on_demand as h
ffmpeg = sys.argv[1]
with tempfile.TemporaryDirectory() as d:
    d = Path(d); h.fixture(ffmpeg, d)
    for arg in sys.argv[2:]:
        label, exe, out = arg.split("="); out = Path(out)
        for kind in ("ts", "mp4"):
            server = h.Server(d); out.unlink(missing_ok=True)
            stamps = []; t0 = time.monotonic()
            class L(list):
                def append(self, x): stamps.append((time.monotonic() - t0, x)); super().append(x)
            server.requests = L()
            player, s = server.start(exe, f"live/all-{kind}", "-Q", "1")
            print(f"== {label} {kind} start {s:.2f} s", flush=True)
            tracks = player.wait("a_l"); time.sleep(1.5)
            for n in (2, 0, 1, 2, 3, 1):
                b = out.stat().st_size if out.exists() else 0; t = time.monotonic() - t0; k = len(stamps)
                player.command(f"a{tracks[n]['id']}"); player.wait("a_s"); r = []
                for _ in range(10):
                    time.sleep(0.5); r.append(out.stat().st_size - b)
                print(f"{label} {kind} -> a{n} at {t:.2f}: {r}", flush=True)
                print("    " + " ".join(f"{x - t:.1f}:{y.split('/')[-1]}" for x, y in stamps[k:]), flush=True)
            player.stop(); server.http.shutdown()

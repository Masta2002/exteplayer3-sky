"""Start time of an HLS master playlist with many audio renditions, old and new player. CI helper only."""
import statistics, sys, tempfile, time
from pathlib import Path
import hls_on_demand as h
ffmpeg, players = sys.argv[1], [a.split("=") for a in sys.argv[2:]]  # name=player=video pes
h.AUDIO = {f"a{i}": (l, "aac", 2, 48000) for i, l in enumerate(("eng", "deu", "fra", "spa", "ita", "por", "nld", "pol", "ces", "hun"))}
h.SECONDS = 12
with tempfile.TemporaryDirectory() as name:
    directory = Path(name)
    original = h.master
    h.master = lambda kind, default="a1", codecs=True, groups="a": original(kind, default, codecs, "aa")
    h.fixture(ffmpeg, directory); server = h.Server(directory)
    print(f"1 video, {len(h.AUDIO)} audio renditions")
    for kind in ("ts", "mp4"):
        for delay in (0.0, 0.03, 0.08, 0.15):
            h.DELAY = delay
            for label, player, pes in players:
                first, asked = [], []
                for _ in range(5):
                    out = Path(pes); out.unlink(missing_ok=True); server.requests.clear(); t = time.monotonic()
                    p = h.Player(player, f"{server.base}/all-{kind}.m3u8")
                    while not (out.exists() and out.stat().st_size) and time.monotonic() - t < 30: time.sleep(0.002)
                    first.append(time.monotonic() - t); asked.append(len(server.requests)); opened = server.opened(); p.stop()
                print(f"{kind:3} delay {delay*1000:3.0f} ms  {label:4} first picture {statistics.median(first):6.2f} s ({min(first):.2f}-{max(first):.2f})  requests {statistics.median(asked):3}  opened {len(opened)}", flush=True)

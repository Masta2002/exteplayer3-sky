"""HLS: only the audio rendition that is played is opened at the start.

Needs an FFmpeg whose HLS demuxer has hls_open_on_demand, and a player that
captures audio and video PES (HOST_AUDIO_OUTPUT, HOST_VIDEO_OUTPUT of
tests/build.sh)."""

import argparse
import http.server
import math
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time

from integration import Player, run

# playlist: language, codec, channels, sample rate. One group per codec.
AUDIO = {"a0": ("eng", "aac", 2, 48000), "a1": ("deu", "aac", 2, 48000), "a2": ("fra", "aac", 1, 44100),
         "a3": ("spa", "aac", 2, 48000), "b0": ("eng", "ac3", 6, 48000), "b1": ("deu", "ac3", 6, 48000)}
CODECS = {"a": "mp4a.40.2", "b": "ac-3"}
SECONDS = 80
DELAY = 0.05


def encode(ffmpeg, directory, name, source, *options):
    for kind, extra in (("ts", ()), ("mp4", ("-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", f"{name}-init.mp4"))):
        suffix = "ts" if kind == "ts" else "m4s"
        run(ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", source, *options, "-f", "hls", "-hls_time", "1",
            "-hls_playlist_type", "vod", *extra, "-hls_segment_filename", str(directory / f"{name}-%03d.{suffix}"),
            str(directory / f"{name}-{kind}.m3u8"))


def master(kind, default="a1", codecs=True, groups="ab"):
    lines = ["#EXTM3U"]
    for name, (language, _, channels, _) in AUDIO.items():
        lines.append(f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="{name[0]}",NAME="{language}",LANGUAGE="{language}",'
                     f'DEFAULT={"YES" if name in (default, "b0") else "NO"},AUTOSELECT=YES,CHANNELS="{channels}",'
                     f'URI="{name}-{kind}.m3u8"')
    for number, group in enumerate(groups):
        named = f',CODECS="mp4v.20.9,{CODECS[group]}"' if codecs else ""
        lines.append(f'#EXT-X-STREAM-INF:BANDWIDTH={500000 * (number + 1)}{named},AUDIO="{group}"\nv{number}-{kind}.m3u8')
    return "\n".join(lines) + "\n"


def fixture(ffmpeg, directory):
    for number, rate in enumerate(("200k", "600k")):
        encode(ffmpeg, directory, f"v{number}", "testsrc2=size=320x180:rate=25", "-t", str(SECONDS),
               "-c:v", "mpeg4", "-g", "25", "-bf", "0", "-b:v", rate)
    for number, (name, (_, codec, channels, rate)) in enumerate(AUDIO.items()):
        encode(ffmpeg, directory, name, f"sine=frequency={300 * (number + 1)}:sample_rate={rate}", "-t", str(SECONDS),
               "-c:a", codec, "-ac", str(channels))
    for kind in ("ts", "mp4"):
        (directory / f"all-{kind}.m3u8").write_text(master(kind))
        (directory / f"nocodecs-{kind}.m3u8").write_text(master(kind, codecs=False))


class Server:
    """Serves the fixture; below /live/ the media playlists are a sliding window."""
    WINDOW = 15

    def __init__(self, directory):
        self.requests = []
        self.fail_alone = set()
        self.started = time.monotonic()
        outer = self

        class Handler(http.server.SimpleHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def __init__(self, *arguments, **keywords):
                super().__init__(*arguments, directory=str(directory), **keywords)

            def handle(self):
                try:
                    super().handle()
                except (ConnectionResetError, BrokenPipeError):
                    pass

            def log_message(self, *_):
                pass

            def do_GET(self):
                outer.requests.append(self.path)
                time.sleep(DELAY)
                # until another rendition is asked for: FFmpeg repeats a
                # request that failed on a kept connection on a new one
                if self.path in outer.fail_alone and len(outer.opened()) < 2:
                    self.send_error(404)
                    return
                live = self.path.startswith("/live/")
                if live:
                    self.path = self.path[5:]
                if not live or not re.match(r"/[vab]\d-\w+\.m3u8$", self.path):
                    super().do_GET()
                    return
                body = outer.window((directory / self.path[1:]).read_text()).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def window(self, text):
        segments = re.findall(r"#EXTINF:[^\n]*\n[^\n]+\n", text)
        head = text[:text.index("#EXTINF")].replace("#EXT-X-PLAYLIST-TYPE:VOD\n", "")
        first = min(int(time.monotonic() - self.started), len(segments) - self.WINDOW)
        head = re.sub(r"(#EXT-X-MEDIA-SEQUENCE:)\d+", rf"\g<1>{first}", head)
        return head + "".join(segments[first:first + self.WINDOW])

    def opened(self):
        """the audio renditions whose playlist was asked for"""
        found = (re.search(r"/([ab]\d)-\w+\.m3u8$", path) for path in self.requests)
        return {match[1] for match in found if match}

    def start(self, executable, name, *options):
        self.requests.clear()
        self.started = time.monotonic()
        player = Player(executable, *options, f"{self.base}/{name}.m3u8")
        try:
            assert player.wait("PLAYBACK_PLAY")["sts"] == 0
        except BaseException:
            player.stop()
            raise
        return player, time.monotonic() - self.started


def wait_for(condition, what, player):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.05)
    raise AssertionError((what, player.messages[-12:]))


def current_track(player):
    while not player.events.empty():
        player.events.get()
    player.command("ac")
    current = player.wait("a_c")
    return current["n"], current["e"], current["c"], current["sr"]


def expected_track(name):
    language, codec, channels, rate = AUDIO[name]
    return language, f"A_{codec.upper()}", channels, rate


def check_start(args, server, name, options, track, opened):
    player, seconds = server.start(args.player, name, *options)
    try:
        assert len(player.wait("a_l")) == len([x for x in AUDIO if x[0] == track[0]])
        time.sleep(1)
        assert current_track(player) == expected_track(track), (name, options, current_track(player))
        assert server.opened() == opened, (name, options, server.opened())
    finally:
        player.stop()
    assert not any("media_error" in message for message in player.messages), player.messages
    print(f"PASS {name} {' '.join(options) or '-'}: {len(opened)} audio renditions opened, {seconds:.2f} s")


def tone(ffmpeg, data, codec):
    """the frequency of the captured elementary stream, by its zero crossings"""
    pcm = subprocess.run([ffmpeg, "-v", "quiet", "-f", codec, "-i", "-", "-ac", "1", "-ar", "48000", "-f", "s16le", "-"],
                         input=data, stdout=subprocess.PIPE, check=False, timeout=30).stdout
    samples = [int.from_bytes(pcm[i:i + 2], "little", signed=True) for i in range(0, len(pcm) - 1, 2)][-24000:]
    assert len(samples) == 24000, len(samples)
    return sum((a < 0) != (b < 0) for a, b in zip(samples, samples[1:]))


def elementary(data):
    """the payload of the audio PES packets that are complete"""
    result = bytearray()
    position = data.find(b"\0\0\1")
    while 0 <= position and position + 9 < len(data):
        size = 6 + int.from_bytes(data[position + 4:position + 6], "big")
        if data[position:position + 3] != b"\0\0\1" or position + size > len(data):
            break
        result += data[position + 9 + data[position + 8]:position + size]
        position += size
    return bytes(result)


def check_switch(args, server, name):
    """-Q 1: the AAC group. Another sample rate and mono in a2."""
    audio = Path(args.audio_output)
    audio.unlink(missing_ok=True)
    player, _ = server.start(args.player, name, "-Q", "1")
    try:
        tracks = player.wait("a_l")
        names = [x for x in AUDIO if x[0] == "a"]
        wait_for(lambda: audio.exists() and audio.stat().st_size > 2000, "audio at the start", player)
        assert server.opened() == {"a1"}, server.opened()
        seen = {"a1"}
        slowest = 0
        if name.startswith("live/"):
            # a rendition opened long after the start must not take the time
            # played so far for an offset when it is selected again
            time.sleep(8)
        for number in (2, 0, 1, 2, 3):
            before = audio.stat().st_size
            player.command(f"a{tracks[number]['id']}")
            assert player.wait("a_s")["sts"] == 0
            seen.add(names[number])
            wait_for(lambda: server.opened() == seen, f"opened {seen}", player)
            selected = time.monotonic()
            while audio.stat().st_size < before + 14000 and time.monotonic() < selected + 6:
                time.sleep(0.05)
            slowest = max(slowest, time.monotonic() - selected)
            time.sleep(0.5)
            assert current_track(player) == expected_track(names[number]), (number, current_track(player))
            data = elementary(audio.read_bytes()[before:])
            assert len(data) > 2000, (name, number, before, len(data), player.messages[-12:])
            crossings = tone(args.ffmpeg, data, "aac")
            wanted = 300 * (number + 1)
            assert math.isclose(crossings, wanted, rel_tol=0.06), (name, number, crossings, wanted)
    finally:
        player.stop()
    assert not any("media_error" in message for message in player.messages), player.messages
    print(f"PASS {name}: a rendition is opened when it is selected, its sound follows, 14 kB after {slowest:.1f} s at most")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--player", required=True)
    parser.add_argument("--ffmpeg", required=True)
    parser.add_argument("--audio-output", required=True)
    args = parser.parse_args()

    options = subprocess.run([args.ffmpeg, "-hide_banner", "-h", "demuxer=hls"],
                             stdout=subprocess.PIPE, check=True, timeout=30).stdout
    if b"hls_open_on_demand" not in options:
        print("SKIP: this FFmpeg has no hls_open_on_demand, it opens all audio renditions")
        return
    with tempfile.TemporaryDirectory(prefix="exteplayer3-hls-on-demand-") as name:
        directory = Path(name)
        fixture(args.ffmpeg, directory)
        server = Server(directory)
        aac = {x for x in AUDIO if x[0] == "a"}
        for kind in ("ts", "mp4"):
            check_start(args, server, f"all-{kind}", (), "b0", {"b0"})
            check_start(args, server, f"all-{kind}", ("-Q", "1"), "a1", {"a1"})
            check_start(args, server, f"all-{kind}", ("-Q", "1", "-t", "2"), "a2", {"a2"})
            check_start(args, server, f"live/all-{kind}", ("-Q", "1"), "a1", {"a1"})
            server.fail_alone.add(f"/a1-{kind}.m3u8")
            check_start(args, server, f"all-{kind}", ("-Q", "1"), "a1", aac)
            server.fail_alone.clear()
            check_switch(args, server, f"all-{kind}")
            check_switch(args, server, f"live/all-{kind}")
        check_start(args, server, "nocodecs-ts", ("-Q", "1"), "a1", aac)
        server.http.shutdown()


if __name__ == "__main__":
    main()

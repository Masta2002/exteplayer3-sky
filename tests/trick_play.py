"""Trick play of the player itself (f<speed>, b<speed>) on the linuxdvb output.

The player winds on keyframes: it seeks from keyframe to keyframe and writes
only those, their PTS scaled by the speed, so the decoder shows them at its
normal pace; no audio is written while it winds. A continue plays on from
the picture on screen. The test plays a 90 s MPEG-TS (MPEG-2 video with a
keyframe every second, AAC) with the host player that captures its video and
audio PES, the fake decoder showing video in real time (EP3_FAKE_VIDEO_LEAD),
once holding 0.2 s of video ahead and once 20 s (a receiver whose decoder
buffers take a minute and more of a film: the play thread has read far ahead
of the picture when the winding starts):
- EPLAYER3_EXTENDED announces "trick":1;
- f8: starts at the picture on screen, not at what was read ahead; the
  position runs about eight times as fast, only I pictures are written, no
  audio;
- c: plays on at the picture on screen, P pictures and audio again; the
  answer comes at once;
- b8: the position runs backwards;
- f16, c, then b32 from the middle: back to the start, PLAYBACK_TRICK_END
  with dir -1, the position stays at the first picture, c plays on there;
- f32 to the end: PLAYBACK_TRICK_END with dir 1, the position stays at the
  last picture (not the decoder clock running on), continue plays on;
- the steps go at least half the speed x 0.3 s (f32: not keyframe by keyframe);
- with -v (live TS mode) the trick play is refused.

usage: trick_play.py --player PLAYER --ffmpeg FFMPEG --video-output PATH --audio-output PATH
the paths are the HOST_VIDEO_OUTPUT / HOST_AUDIO_OUTPUT compiled into PLAYER;
they are removed afterwards.
"""

import argparse
import os
from pathlib import Path
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import integration  # noqa: E402  (Player, run)

SECONDS = 90
VIDEO_PES = b"\x00\x00\x01\xe0"


def picture_types(data):
    """MPEG-2 picture_coding_type of each picture (1 I, 2 P, 3 B) in the
    video PES of data, from the first PES header on"""
    types = []
    start = data.find(VIDEO_PES)
    while start >= 0:
        end = data.find(VIDEO_PES, start + 4)
        pes = data[start:end if end >= 0 else len(data)]
        if len(pes) > 9:
            payload = pes[9 + pes[8]:]
            pos = payload.find(b"\x00\x00\x01\x00")
            while 0 <= pos and pos + 5 < len(payload):
                types.append((payload[pos + 5] >> 3) & 7)
                pos = payload.find(b"\x00\x00\x01\x00", pos + 4)
        start = end
    return types


def size(path):
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


class Run:
    def __init__(self, player, video, audio):
        self.player = player
        self.video = video
        self.audio = audio

    def position(self):
        count = len(self.player.messages)
        self.player.command("j")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            values = [m["J"]["ms"] for m in self.player.messages[count:] if "J" in m]
            if values:
                return values[-1]
            time.sleep(0.02)
        raise AssertionError(("no position", self.player.messages[-6:]))

    def answer(self, command, name, timeout=5, count=None):
        if count is None:
            count = len(self.player.messages)
        if command:
            self.player.command(command)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for m in self.player.messages[count:]:
                if name in m:
                    return m[name]
            time.sleep(0.02)
        raise AssertionError((command, "no answer", name, self.player.messages[-6:]))

    def track(self, seconds):
        """positions every 0.25 s for seconds"""
        values = []
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            values.append(self.position())
            time.sleep(0.25)
        return values

    def resume(self, what):
        """c: answered at once (the play thread drops packet after packet
        while it winds and must leave the lock to the command)"""
        start = time.monotonic()
        reply = self.answer("c", "PLAYBACK_CONTINUE")
        took = time.monotonic() - start
        assert reply["sts"] == 0, (what, reply)
        assert took < 1.0, (what, "PLAYBACK_CONTINUE only after", took)
        return took


def wound(run, command, seconds):
    reply = run.answer(command, "PLAYBACK_FASTFORWARD" if command[0] == "f" else "PLAYBACK_FASTBACKWARD")
    assert reply["sts"] == 0, (command, reply)
    # what was written before the clear of the start is not counted
    time.sleep(0.5)
    v0, a0 = size(run.video), size(run.audio)
    positions = run.track(seconds)
    v1, a1 = size(run.video), size(run.audio)
    return positions, run.video.read_bytes()[v0:v1], a1 - a0


def stopped_log(player):
    """stops the player (its output is written out at the end), its log"""
    fd = os.dup(player.log.fileno())
    try:
        if player.process.poll() is None:
            player.stop()
        return os.pread(fd, 1 << 22, 0).decode(errors="replace")
    finally:
        os.close(fd)


def stands(run, what):
    """two positions half a second apart: the same (the winding stands)"""
    first = run.position()
    time.sleep(0.5)
    second = run.position()
    assert first == second, (what, "position runs on while the winding stands", first, second)
    return first


def sequence(run, video, audio, name):
    player = run.player
    time.sleep(3)
    p0 = run.position()

    positions, pes, audio_bytes = wound(run, "f8", 3)
    types = picture_types(pes)
    assert positions[0] <= p0 + 8000, (name, "f8: not started at the picture on screen", p0, positions)
    assert positions == sorted(positions), (name, "f8: position not rising", positions)
    assert positions[-1] - positions[0] >= 12000, (name, "f8: not about 8x", p0, positions)
    assert types and set(types) == {1}, (name, "f8: not only I pictures", types[:40])
    assert audio_bytes == 0, (name, "f8: audio written while winding", audio_bytes)
    print(f"PASS {name} f8: from {p0} ms, position {positions[0]} -> {positions[-1]} ms in 3 s, "
          f"{len(types)} pictures, all I, no audio")

    last = run.position()
    took = run.resume(f"{name} c after f8")
    time.sleep(1.5)
    v0, a0 = size(video), size(audio)
    after = run.track(2)
    v1, a1 = size(video), size(audio)
    types = picture_types(video.read_bytes()[v0:v1])
    assert last - 1000 <= after[0] <= last + 4500, (name, "continue: not at the picture on screen", last, after)
    assert 1000 <= after[-1] - after[0] <= 3000, (name, "continue: not at normal speed", after)
    assert 2 in types, (name, "continue: no P pictures", types[:40])
    assert a1 > a0, (name, "continue: no audio")
    print(f"PASS {name} continue: answered after {took:.2f} s, plays on at {after[0]} ms "
          f"(picture on screen {last} ms), P pictures and audio again")

    positions, pes, audio_bytes = wound(run, "b8", 2)
    assert positions == sorted(positions, reverse=True), (name, "b8: position not falling", positions)
    assert positions[0] - positions[-1] >= 6000, (name, "b8: not about 8x backwards", positions)
    assert set(picture_types(pes)) == {1}, (name, "b8: not only I pictures", picture_types(pes)[:40])
    assert audio_bytes == 0, (name, "b8: audio written while winding", audio_bytes)
    print(f"PASS {name} b8: position {positions[0]} -> {positions[-1]} ms in 2 s")
    run.resume(f"{name} c after b8")
    time.sleep(1.5)

    positions, _, _ = wound(run, "f16", 2)
    took = run.resume(f"{name} c after f16")
    time.sleep(1.5)
    middle = run.position()
    print(f"PASS {name} f16 to {positions[-1]} ms, continue answered after {took:.2f} s, plays at {middle} ms")

    count = len(player.messages)
    reply = run.answer("b32", "PLAYBACK_FASTBACKWARD")
    assert reply["sts"] == 0, reply
    end = run.answer(None, "PLAYBACK_TRICK_END", timeout=10, count=count)
    assert end.get("dir") == -1, (name, end)
    start = stands(run, f"{name} b32 at the start")
    assert start <= 4000, (name, "b32: trick end not at the start", middle, start)
    run.resume(f"{name} c after b32")
    time.sleep(1.5)
    resumed = run.position()
    assert resumed <= start + 4000, (name, "c after b32: not at the first picture", start, resumed)
    print(f"PASS {name} b32 from {middle} ms: PLAYBACK_TRICK_END dir -1, stands at {start} ms, "
          f"plays on at {resumed} ms")

    count = len(player.messages)
    reply = run.answer("f32", "PLAYBACK_FASTFORWARD")
    assert reply["sts"] == 0, reply
    end = run.answer(None, "PLAYBACK_TRICK_END", timeout=15, count=count)
    assert end.get("dir") == 1, (name, end)
    stop = stands(run, f"{name} f32 at the end")
    assert (SECONDS - 15) * 1000 <= stop <= SECONDS * 1000, (name, "f32: trick end not at the end", stop)
    run.resume(f"{name} c after f32")
    print(f"PASS {name} f32: PLAYBACK_TRICK_END dir 1, stands at {stop} ms")


def check(args, media, lead):
    video, audio = Path(args.video_output), Path(args.audio_output)
    name = f"lead {lead} ms"
    player = integration.Player(args.player, "-L", "FFMPEG_DEBUG_LEVEL:10", str(media),
                                env=dict(os.environ, EP3_FAKE_VIDEO_LEAD=lead))
    run = Run(player, video, audio)
    try:
        player.wait("PLAYBACK_PLAY")
        extended = next(m["EPLAYER3_EXTENDED"] for m in player.messages if "EPLAYER3_EXTENDED" in m)
        assert extended.get("trick") == 1, ("trick play not announced", extended)
        sequence(run, video, audio, name)
    except BaseException:
        text = stopped_log(player)
        print(f"player exit {player.process.poll()}, messages {player.messages[-20:]}\nlog end:\n{text[-6000:]}",
              file=sys.stderr)
        raise
    else:
        text = stopped_log(player)
    finally:
        if player.process.poll() is None:
            player.stop()
    lines = [line.split("] ", 1)[-1] for line in text.splitlines() if "trick: " in line]
    print(f"{len(lines)} trick lines, the last ones:\n  " + "\n  ".join(lines[-16:]))
    # f32 over about 80 s of the file: 9.6 s steps, read over to at least
    # 4.8 s; a seek of MPEG-TS landing on the next keyframe each time (1 s)
    # gives 70 and more
    begin = max(i for i, line in enumerate(lines) if line.startswith("trick: speed 32"))
    pictures = sum(1 for line in lines[begin:] if line.startswith("trick: keyframe") and " as " in line)
    assert pictures < 25, (name, "f32: the steps of the trick play are too short", pictures)
    print(f"PASS {name} f32: {pictures} pictures written (steps of at least half of 32 x 0.3 s)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--player", required=True)
    parser.add_argument("--ffmpeg", required=True)
    parser.add_argument("--video-output", required=True)
    parser.add_argument("--audio-output", required=True)
    args = parser.parse_args()
    try:
        with tempfile.TemporaryDirectory(prefix="exteplayer3-trick-") as directory:
            root = Path(directory)
            media = root / "media.ts"
            integration.run(args.ffmpeg, "-y", "-f", "lavfi", "-i", f"testsrc=size=64x64:rate=25:duration={SECONDS}",
                            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={SECONDS}",
                            "-map", "0:v", "-map", "1:a", "-c:v", "mpeg2video", "-g", "25", "-bf", "0",
                            "-c:a", "aac", "-ac", "2", "-f", "mpegts", str(media))
            for lead in ("200", "20000"):
                check(args, media, lead)

            video, audio = Path(args.video_output), Path(args.audio_output)
            live = integration.Player(args.player, "-v", str(media), env=dict(os.environ, EP3_FAKE_VIDEO_LEAD="200"))
            try:
                live.wait("PLAYBACK_PLAY")
                time.sleep(2)
                reply = Run(live, video, audio).answer("f8", "PLAYBACK_FASTFORWARD")
                assert reply["sts"] != 0, ("live TS mode: trick play not refused", reply)
                print("PASS live TS mode (-v): f8 refused")
            finally:
                live.stop()
    finally:
        Path(args.video_output).unlink(missing_ok=True)
        Path(args.audio_output).unlink(missing_ok=True)


if __name__ == "__main__":
    main()

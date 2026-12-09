"""Trick play of the player itself (f<speed>, b<speed>) on the linuxdvb output.

The player winds on keyframes: it seeks from keyframe to keyframe and writes
only those, their PTS scaled by the speed, so the decoder shows them at its
normal pace; no audio is written while it winds. A continue plays on from
the last picture. The test plays a 90 s MPEG-TS (MPEG-2 video with a
keyframe every second, AAC) with the host player that captures its video and
audio PES, the fake decoder showing video in real time (EP3_FAKE_VIDEO_LEAD):
- EPLAYER3_EXTENDED announces "trick":1;
- f8: the position runs about eight times as fast, only I pictures are
  written, no audio;
- c: plays on near the last picture, P pictures and audio again;
- b8: the position runs backwards;
- f32 near the end: PLAYBACK_TRICK_END with dir 1, continue plays on;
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


def check(args, media):
    video, audio = Path(args.video_output), Path(args.audio_output)
    player = integration.Player(args.player, "-L", "FFMPEG_DEBUG_LEVEL:10", str(media),
                                env=dict(os.environ, EP3_FAKE_VIDEO_LEAD="200"))
    run = Run(player, video, audio)
    try:
        player.wait("PLAYBACK_PLAY")
        extended = next(m["EPLAYER3_EXTENDED"] for m in player.messages if "EPLAYER3_EXTENDED" in m)
        assert extended.get("trick") == 1, ("trick play not announced", extended)
        time.sleep(3)
        p0 = run.position()

        positions, pes, audio_bytes = wound(run, "f8", 3)
        types = picture_types(pes)
        assert positions == sorted(positions), ("f8: position not rising", positions)
        assert positions[-1] - positions[0] >= 12000, ("f8: not about 8x", p0, positions)
        assert types and set(types) == {1}, ("f8: not only I pictures", types[:40])
        assert audio_bytes == 0, ("f8: audio written while winding", audio_bytes)
        last = positions[-1]
        print(f"PASS f8: position {positions[0]} -> {last} ms in 3 s, {len(types)} pictures, all I, no audio")

        reply = run.answer("c", "PLAYBACK_CONTINUE")
        assert reply["sts"] == 0, reply
        time.sleep(1.5)
        v0, a0 = size(video), size(audio)
        after = run.track(2)
        v1, a1 = size(video), size(audio)
        types = picture_types(video.read_bytes()[v0:v1])
        assert last - 3000 <= after[0] <= last + 5000, ("continue: not near the last picture", last, after)
        assert 1000 <= after[-1] - after[0] <= 3000, ("continue: not at normal speed", after)
        assert 2 in types, ("continue: no P pictures", types[:40])
        assert a1 > a0, "continue: no audio"
        print(f"PASS continue: plays on at {after[0]} ms (last picture {last} ms), P pictures and audio again")

        positions, pes, audio_bytes = wound(run, "b8", 2)
        assert positions == sorted(positions, reverse=True), ("b8: position not falling", positions)
        assert positions[0] - positions[-1] >= 6000, ("b8: not about 8x backwards", positions)
        assert set(picture_types(pes)) == {1}, ("b8: not only I pictures", picture_types(pes)[:40])
        assert audio_bytes == 0, ("b8: audio written while winding", audio_bytes)
        print(f"PASS b8: position {positions[0]} -> {positions[-1]} ms in 2 s")
        reply = run.answer("c", "PLAYBACK_CONTINUE")
        assert reply["sts"] == 0, reply
        time.sleep(1.5)

        count = len(player.messages)
        reply = run.answer("f32", "PLAYBACK_FASTFORWARD")
        assert reply["sts"] == 0, reply
        end = run.answer(None, "PLAYBACK_TRICK_END", timeout=15, count=count)
        assert end.get("dir") == 1, end
        stop = run.position()
        assert stop >= (SECONDS - 15) * 1000, ("f32: trick end not near the end", stop)
        reply = run.answer("c", "PLAYBACK_CONTINUE")
        assert reply["sts"] == 0, reply
        print(f"PASS f32: PLAYBACK_TRICK_END at {stop} ms, continue sts 0")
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
    # the seeks of the trick play, for the record: target and the keyframe found
    steps = [line.split("] ", 1)[-1] for line in text.splitlines() if "trick: seek" in line or "trick: keyframe" in line]
    print(f"{len(steps)} trick lines, the last ones:\n  " + "\n  ".join(steps[-24:]))
    # about 30 keyframes when every seek goes at least half the step (f8:
    # 2.4 s, b8, f32: 9.6 s); a seek of MPEG-TS that lands on the next
    # keyframe each time (1 s) gives more than 70
    pictures = sum(1 for line in steps if line.startswith("trick: keyframe"))
    assert pictures < 50, ("the steps of the trick play are too short", pictures)
    print(f"PASS {pictures} pictures written while winding (steps of at least half the speed x 0.3 s)")

    live = integration.Player(args.player, "-v", str(media), env=dict(os.environ, EP3_FAKE_VIDEO_LEAD="200"))
    try:
        live.wait("PLAYBACK_PLAY")
        time.sleep(2)
        reply = Run(live, video, audio).answer("f8", "PLAYBACK_FASTFORWARD")
        assert reply["sts"] != 0, ("live TS mode: trick play not refused", reply)
        print("PASS live TS mode (-v): f8 refused")
    finally:
        live.stop()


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
            check(args, media)
    finally:
        Path(args.video_output).unlink(missing_ok=True)
        Path(args.audio_output).unlink(missing_ok=True)


if __name__ == "__main__":
    main()

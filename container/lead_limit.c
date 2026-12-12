/*
 * DIAG: lead limit against the decoder clocks, included by container_ffmpeg.c.
 *
 * Some drivers take far more than the decoder plays soon (40 to 100 s seen
 * on a Vu+ Ultimo 4K with YouTube) and, after a video write blocked for long,
 * throw part of it away: the picture jumps ahead and the sound runs after it.
 * Here a packet is held back while its PTS is more than the limit ahead of
 * the clock of its own decoder (VIDEO_GET_PTS, AUDIO_GET_PTS).
 * EP3_LEAD_LIMIT_MS=<ms> sets the limit, default 15000; 0 or negative: off.
 * Not in trick play, nor while paused or seeking; a seek, stop or a clock
 * that stands for LEAD_STUCK_MS lets the packet go.
 */
#include <stdlib.h>
#include <time.h>

#define LEAD_DEFAULT_MS 15000
#define LEAD_STUCK_MS   3000
#define LEAD_PTS_MASK   0x1FFFFFFFFLL   /* 33 bit */

static int32_t g_lead_ms = -1;   /* -1: environment not read yet */
/* ms held per stream in all (0 video, 1 audio; they wrap), read by the
 * status line; the play thread writes them */
static volatile uint32_t g_lead_held_ms[2];
static int g_lead_holding[2];

static int64_t LeadNowMs(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000LL + ts.tv_nsec / 1000000LL;
}

static int32_t LeadLimitMs(void)
{
    if (g_lead_ms < 0)
    {
        const char *env = getenv("EP3_LEAD_LIMIT_MS");
        int32_t ms = env && *env ? atoi(env) : LEAD_DEFAULT_MS;
        g_lead_ms = ms > 0 ? ms : 0;
        ffmpeg_err("DIAG lead limit: %d ms%s\n", g_lead_ms, g_lead_ms ? "" : " (off)");
    }
    return g_lead_ms;
}

void container_ffmpeg_get_lead_held(uint32_t total[2])
{
    total[0] = g_lead_held_ms[0];
    total[1] = g_lead_held_ms[1];
}

/* weak: the unit tests link the container without an output */
extern void LinuxDvbDiag(LinuxDvbDiag_t *diag) __attribute__((weak));

/* the clock of the decoder of the stream, -1 none (not running yet) */
static int64_t LeadClock(int32_t audio)
{
    LinuxDvbDiag_t diag;

    if (!LinuxDvbDiag)
        return -1;
    LinuxDvbDiag(&diag);
    return audio ? diag.audioPts : diag.videoPts;
}

/* how far pts is ahead of clock, in 90 kHz, over the 33 bit wrap */
static int64_t LeadAhead(int64_t pts, int64_t clock)
{
    int64_t d = (pts - clock) & LEAD_PTS_MASK;

    return d > (LEAD_PTS_MASK >> 1) ? d - LEAD_PTS_MASK - 1 : d;
}

static int LeadMayWait(Context_t *ctx, void *stamp)
{
    PlaybackHandler_t *pb = ctx->playback;

    return pb->isPlaying && !pb->isPaused && !pb->isSeeking && !pb->isForwarding &&
           !pb->BackWard && !pb->SlowMotion && !pb->abortRequested && 0 == PlaybackDieNow(0) &&
           __atomic_load_n(&pb->stamp, __ATOMIC_SEQ_CST) == stamp;
}

/* pts in 90 kHz units (the DTS for video); returns when it may be written */
static void LeadLimitWait(Context_t *ctx, int32_t audio, int64_t pts)
{
    int32_t limitMs = LeadLimitMs();
    int64_t limit, clock, lastClock, ahead, start, lastMove, now;
    void *stamp;

    if (!limitMs || !ctx || !ctx->playback || pts < 0 || pts == (int64_t)INVALID_PTS_VALUE)
        return;
    stamp = __atomic_load_n(&ctx->playback->stamp, __ATOMIC_SEQ_CST);
    if (!LeadMayWait(ctx, stamp))
        return;
    clock = LeadClock(audio);
    if (clock <= 0)
        return;
    limit = (int64_t)limitMs * 90LL;
    ahead = LeadAhead(pts, clock);
    if (ahead <= limit)
    {
        g_lead_holding[audio] = 0;
        return;
    }
    /* far off: a jump of the stream or of the clock, not a full buffer */
    if (ahead > limit + 300LL * 90000LL)
        return;

    if (!g_lead_holding[audio])
    {
        g_lead_holding[audio] = 1;
        ffmpeg_err("DIAG lead limit: %s %"PRId64" ms ahead of its decoder (pts %"PRId64" clock %"PRId64"), holding\n",
                   audio ? "audio" : "video", ahead / 90, pts / 90, clock / 90);
    }
    start = lastMove = LeadNowMs();
    lastClock = clock;
    while (LeadMayWait(ctx, stamp))
    {
        uint32_t serial = PlaybackChangeSerial();

        /* pause, seek and stop wake it */
        PlaybackWaitChange(serial, 40);
        now = LeadNowMs();
        clock = LeadClock(audio);
        if (clock <= 0)
            break;
        if (clock != lastClock)
        {
            lastClock = clock;
            lastMove = now;
        }
        else if (now - lastMove >= LEAD_STUCK_MS)
        {
            ffmpeg_err("DIAG lead limit: %s clock stands at %"PRId64" ms for %"PRId64" ms, packet goes\n",
                       audio ? "audio" : "video", clock / 90, now - lastMove);
            break;
        }
        if (LeadAhead(pts, clock) <= limit)
            break;
    }
    g_lead_held_ms[audio] += (uint32_t)(LeadNowMs() - start);
}

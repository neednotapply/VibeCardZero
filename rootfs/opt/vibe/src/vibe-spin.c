/*
 * vibe-spin: the boot banner's spinning emblem (vibe.splash has the whole story).
 *
 * Draws only the emblem's band: the rows of the picture the emblem's square covers, the full
 * picture width. The emblem turns once, clockwise (cubic ease in and out), motion-blurred, speed
 * lines running around it while it moves, then rests upright, and repeats. In C, because Python
 * can't turn 10,000 pixels 30 times a second on this machine. Built by the initramfs hook
 * (/etc/initramfs-tools/hooks/vibe-splash).
 *
 * The blur costs the same however long it is: the turning part of the emblem is resampled once
 * into radius x angle, with running sums along the angle, and a blurred pixel is the difference
 * of two sums. Only what can change is redrawn: that disc and the ring the lines run in. The
 * black ring and its shadow look the same at every angle.
 *
 *   vibe-spin --fb /dev/fbN --data FILE [--epoch MS] [--pidfile FILE] [--early] [--seconds N]
 *   vibe-spin --raw WxHxBPPxSTRIDE --data FILE --at MS --out FILE [--repeat N]     (tests)
 *
 * --epoch   CLOCK_MONOTONIC, in ms, at which a cycle starts (with its rest); default now. Two
 *           renderers with the same epoch draw the same frames.
 * --early   in the initramfs: stop as soon as tty8 isn't in front, so it never draws over the
 *           launcher, or once the picture above the band has been gone for a second (moving the
 *           consoles to the LCD draws on it for a moment). Logs to the kernel log. The
 *           initramfs is emptied under it, so everything is opened at the start.
 * --pidfile gets "pid epoch" once everything is open: from then on the initramfs may go. The
 *           file must exist. Creating one could put it in the old root while run-init empties
 *           that, and run-init, finding a directory not empty, would stop the boot.
 *
 * The data file (little-endian): "VIBESPN1", u32 bg_w, bg_h, em_w, em_h, spin_ms, hold_ms,
 * the picture as RGB, the emblem as RGBA (straight alpha).
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/fb.h>
#include <math.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <time.h>
#include <unistd.h>

/* The speed lines: streaks on circles around the emblem, turning with it, drawn over the
 * picture and under the emblem. Their tails grow and fade in with the speed. Each row is one
 * streak: radius and half width (at the head) in picture pixels, tail length in degrees at full
 * speed, and where its head is when the emblem is upright (degrees clockwise from the top). For
 * another style (say three wide comets), change this table (32 rows at most); they must fit in
 * the emblem's square. */
static const struct streak { double radius, half_width, tail, phase; } STREAKS[] = {
    { 63.5, 1.7, 120,  10 },
    { 68.5, 1.5,  85,  45 },
    { 74.0, 1.3, 110,  -5 },
    { 63.5, 1.7, 110, 190 },
    { 68.5, 1.5,  95, 225 },
    { 74.0, 1.3,  80, 170 },
    { 79.0, 1.1,  60,  20 },
    { 79.0, 1.1,  60, 200 },
};
static const uint8_t STREAK_RGB[3] = { 255, 244, 236 };                        /* warm white */
#define EDGE_SOFT   2.0         /* px the dark edge reaches beyond the streak, for contrast */
#define EDGE_ALPHA  0.45
#define HEAD_LEAD   0.05        /* radians over which a head fades in ahead of itself */
#define MIN_SPEED   0.02        /* of full speed: slower than this, no streaks */

#define FPS         30
#define STILL_MS    200         /* a resting frame is rewritten this often */
#define OVER_MS     1000        /* --early: drawn over for this long, it gives up */
#define SHUTTER     1.5         /* frames of motion blurred into one */
#define BINS        1024        /* angles of the emblem in polar coordinates */
#define RSTEP       0.5         /* px between its radii */
#define BLUR_MAX    256         /* bins: a sum of this many 8-bit values still fits 16 bits */
#define NSTREAKS    (sizeof STREAKS / sizeof *STREAKS)
#define TURN        65536       /* angles as fractions of a turn */
#define KSTEPS      1024
_Static_assert(NSTREAKS <= 32 && !(BINS & (BINS - 1)), "streak bits and angle mask");

static int bg_w, bg_h, em_w, em_h, spin_ms, hold_ms;
static uint8_t *bg;             /* RGB */
static uint32_t *sprite;        /* premultiplied RGBA, red in the low byte */

/* the framebuffer */
static struct geo {
    int width, height, bpp, stride, nb;
    int off[3], len[3];
    long origin;
} fb;

/* where the picture lands on it, as vibe.splash.render() does it */
static int scale, ow, oh, org_x, org_y, sx, sy;
static int band_top, band_rows;             /* output rows of the picture area: [top, top+rows) */
static int em_x, em_y;                      /* the emblem's square in picture pixels */

static uint8_t *base;           /* the band showing the plain picture, in the screen's format */
static uint8_t *frame;          /* the band being drawn */
static uint8_t *under;          /* the emblem's square before the emblem: picture and streaks */
static uint32_t *shown;         /* the emblem as this frame shows it, like sprite */

/* the pixels the streaks can reach: radius 8.8, a bit per streak that comes this far out */
static struct ring { uint32_t at, streaks; uint16_t angle, radius; } *ring;
static int nring;
/* the pixels that turn: their angle bin and radius row */
static struct face { uint32_t at; uint16_t bin, row; } *face;
static int nface;
static uint64_t *sums;          /* per radius row, BINS + 1 running sums of RGBA, 16 bits each */
static uint8_t lut_width[KSTEPS + 1], lut_alpha[KSTEPS + 1];    /* k^0.6 and k^0.8, 0..255 */

static volatile sig_atomic_t stopped;
static int early, kmsg = -1;

static void say(const char *fmt, const char *arg)
{
    char line[256];
    int n = snprintf(line, sizeof line, "vibe-spin: ");
    n += snprintf(line + n, sizeof line - n - 1, fmt, arg);
    if (n > (int)sizeof line - 2)
        n = sizeof line - 2;
    line[n++] = '\n';
    if (write(kmsg >= 0 ? kmsg : 2, line, n) < 0)
        return;
}

static void die(const char *fmt, const char *arg)
{
    say(fmt, arg);
    exit(1);
}

static void *alloc(size_t n)
{
    void *p = calloc(1, n ? n : 1);
    if (!p)
        die("out of memory%s", "");
    return p;
}

static inline unsigned div255(unsigned x) { return (x + 127) / 255; }

/* the data file ------------------------------------------------------------------------- */
static uint32_t le32(const uint8_t *p)
{
    return p[0] | p[1] << 8 | p[2] << 16 | (uint32_t)p[3] << 24;
}

static void load(const char *path)
{
    FILE *f = fopen(path, "rb");
    uint8_t head[32], px[4];
    uint32_t v[6];
    if (!f)
        die("can't open %s", path);
    if (fread(head, 1, 32, f) != 32 || memcmp(head, "VIBESPN1", 8))
        die("%s: not a vibe-spin data file", path);
    for (int i = 0; i < 6; i++)
        v[i] = le32(head + 8 + 4 * i);
    if (v[0] < 2 || v[0] > 4096 || v[1] < 2 || v[1] > 4096 || v[2] < 2 || v[2] > v[0]
            || v[3] < 2 || v[3] > v[1] || v[2] > 1024 || v[3] > 1024
            || v[4] < 1 || v[4] > 60000 || v[5] > 60000)
        die("%s: impossible sizes", path);
    bg_w = v[0], bg_h = v[1], em_w = v[2], em_h = v[3], spin_ms = v[4], hold_ms = v[5];
    size_t nbg = (size_t)bg_w * bg_h * 3, nem = (size_t)em_w * em_h;
    if (fseek(f, 0, SEEK_END) || ftell(f) != (long)(32 + nbg + nem * 4) || fseek(f, 32, SEEK_SET))
        die("%s: wrong length", path);
    bg = alloc(nbg);
    sprite = alloc(nem * 4);
    if (fread(bg, 1, nbg, f) != nbg)
        die("%s: short read", path);
    for (size_t i = 0; i < nem; i++) {
        if (fread(px, 1, 4, f) != 4)
            die("%s: short read", path);
        sprite[i] = div255(px[0] * px[3]) | div255(px[1] * px[3]) << 8
                  | div255(px[2] * px[3]) << 16 | (uint32_t)px[3] << 24;
    }
    fclose(f);
}

/* geometry ------------------------------------------------------------------------------ */
static void colour(const uint8_t *rgb, uint8_t *out)
{
    uint32_t v = 0;
    for (int c = 0; c < 3; c++)
        if (fb.len[c])
            v |= (uint32_t)(rgb[c] >> (8 - fb.len[c])) << fb.off[c];
    for (int i = 0; i < fb.nb; i++)
        out[i] = v >> (8 * i);
}

/* one picture pixel, `scale` wide and tall, into the band buffer `buf` */
static void put(uint8_t *buf, int px, int py, const uint8_t *rgb)
{
    int left = px * scale - sx, right = left + scale;
    int top = py * scale - sy, bottom = top + scale;
    if (left < 0) left = 0;
    if (right > ow) right = ow;
    if (top < band_top) top = band_top;
    if (bottom > band_top + band_rows) bottom = band_top + band_rows;
    if (left >= right || top >= bottom)
        return;
    uint8_t *first = buf + (size_t)(top - band_top) * fb.stride + (size_t)(org_x + left) * fb.nb;
    uint8_t one[4];
    colour(rgb, one);
    for (int x = 0; x < right - left; x++)
        memcpy(first + x * fb.nb, one, fb.nb);
    for (int y = 1; y < bottom - top; y++)
        memcpy(first + (size_t)y * fb.stride, first, (size_t)(right - left) * fb.nb);
}

static void layout(void)
{
    scale = fb.width / bg_w < fb.height / bg_h ? fb.width / bg_w : fb.height / bg_h;
    if (scale < 1)
        scale = 1;
    ow = bg_w * scale < fb.width ? bg_w * scale : fb.width;
    oh = bg_h * scale < fb.height ? bg_h * scale : fb.height;
    org_x = (fb.width - ow) / 2, org_y = (fb.height - oh) / 2;
    sx = (bg_w * scale - ow) / 2, sy = (bg_h * scale - oh) / 2;
    em_x = (bg_w - em_w) / 2, em_y = (bg_h - em_h) / 2;
    int a = em_y * scale - sy, b = (em_y + em_h) * scale - sy;
    if (a < 0) a = 0;
    if (b > oh) b = oh;
    band_top = a, band_rows = b > a ? b - a : 0;
    if (!band_rows)
        die("the screen is too small%s", "");

    base = alloc((size_t)band_rows * fb.stride);
    frame = alloc((size_t)band_rows * fb.stride);
    for (int py = 0; py < bg_h; py++)
        for (int px = 0; px < bg_w; px++)
            put(base, px, py, bg + (py * bg_w + px) * 3);
    memcpy(frame, base, (size_t)band_rows * fb.stride);
}

/* tables made once, so a frame needs no atan2, sqrt or pow ------------------------------- */
static double turn_of(double dx, double dy)             /* 0 up, clockwise, in turns */
{
    double t = atan2(dx, -dy) / (2 * M_PI);
    return t < 0 ? t + 1 : t;
}

/* The sprite at x, y (bilinear), spread over the four 16-bit lanes of a sum. */
static uint64_t sample(double x, double y)
{
    int i = (int)floor(x), j = (int)floor(y);
    i = i < 0 ? 0 : i > em_w - 2 ? em_w - 2 : i;
    j = j < 0 ? 0 : j > em_h - 2 ? em_h - 2 : j;
    double fx = x - i, fy = y - j;
    fx = fx < 0 ? 0 : fx > 1 ? 1 : fx;
    fy = fy < 0 ? 0 : fy > 1 ? 1 : fy;
    const uint32_t *p = sprite + j * em_w + i;
    uint64_t v = 0;
    for (int c = 0; c < 4; c++) {
        double a = (p[0] >> 8 * c & 255) * (1 - fx) + (p[1] >> 8 * c & 255) * fx;
        double b = (p[em_w] >> 8 * c & 255) * (1 - fx) + (p[em_w + 1] >> 8 * c & 255) * fx;
        v |= (uint64_t)lround(a * (1 - fy) + b * fy) << 16 * c;
    }
    return v;
}

static int by_row(const void *a, const void *b)
{
    const struct face *p = a, *q = b;
    return p->row != q->row ? p->row - q->row : p->bin - q->bin;
}

static void prepare(void)
{
    double cx = (em_w - 1) / 2.0, cy = (em_h - 1) / 2.0, turning = 0;
    size_t n = (size_t)em_w * em_h;

    under = alloc(n * 3);
    shown = alloc(n * sizeof *shown);
    ring = alloc(n * sizeof *ring);
    face = alloc(n * sizeof *face);
    memcpy(shown, sprite, n * sizeof *shown);
    for (int y = 0; y < em_h; y++)
        memcpy(under + y * em_w * 3, bg + ((em_y + y) * bg_w + em_x) * 3, (size_t)em_w * 3);

    /* Turning only shows where the emblem has colour: the black ring and the shadow outside
     * it are the same all round, so they stay as they are. */
    for (int y = 0; y < em_h; y++)
        for (int x = 0; x < em_w; x++) {
            uint32_t p = sprite[y * em_w + x];
            if (((p & 255) > 8 || (p >> 8 & 255) > 8 || (p >> 16 & 255) > 8)
                    && hypot(x - cx, y - cy) > turning)
                turning = hypot(x - cx, y - cy);
        }
    turning += 1;

    for (int y = 0; y < em_h; y++)
        for (int x = 0; x < em_w; x++) {
            double r = hypot(x - cx, y - cy), turn = turn_of(x - cx, y - cy);
            uint32_t at = y * em_w + x, near = 0;
            if (r <= turning) {
                face[nface].at = at;
                face[nface].bin = (uint16_t)(lround(turn * BINS) % BINS);
                face[nface].row = (uint16_t)lround(r / RSTEP);
                nface++;
            }
            for (unsigned i = 0; i < NSTREAKS; i++)
                if (fabs(r - STREAKS[i].radius) < STREAKS[i].half_width + EDGE_SOFT)
                    near |= 1u << i;
            if (near && r < 255) {
                ring[nring].at = at;
                ring[nring].streaks = near;
                ring[nring].angle = (uint16_t)lround(turn * TURN);
                ring[nring].radius = (uint16_t)lround(r * 256);
                nring++;
            }
        }

    qsort(face, nface, sizeof *face, by_row);   /* so blur() reads `sums` front to back */

    int rows = (int)lround(turning / RSTEP) + 1;
    double sines[BINS], cosines[BINS];
    for (int b = 0; b < BINS; b++) {
        sines[b] = sin(2 * M_PI * b / BINS);
        cosines[b] = cos(2 * M_PI * b / BINS);
    }
    sums = alloc((size_t)rows * (BINS + 1) * sizeof *sums);
    for (int k = 0; k < rows; k++) {
        uint64_t *row = sums + (size_t)k * (BINS + 1), total = 0;
        for (int b = 0; b < BINS; b++) {
            total += sample(cx + k * RSTEP * sines[b], cy - k * RSTEP * cosines[b]);
            row[b + 1] = total;         /* wraps round; differences stay right */
        }
    }
    for (int i = 0; i <= KSTEPS; i++) {
        lut_width[i] = (uint8_t)lround(255 * pow((double)i / KSTEPS, 0.6));
        lut_alpha[i] = (uint8_t)lround(255 * pow((double)i / KSTEPS, 0.8));
    }
}

/* drawing ------------------------------------------------------------------------------- */
/* The streaks into `under`: heads at angle `angle` (radians) plus their phase. */
static void streaks(double angle, double speed)
{
    int head[NSTREAKS], tail[NSTREAKS], radius[NSTREAKS], width[NSTREAKS];
    uint32_t per[NSTREAKS];                     /* KSTEPS per tail, 16.16 */
    int on = speed > MIN_SPEED;
    int lead = (int)lround(HEAD_LEAD / (2 * M_PI) * TURN);
    int gain = (int)lround(256 * (speed * 1.5 < 1 ? speed * 1.5 : 1));
    int edge_gain = (int)lround(gain * EDGE_ALPHA);

    for (unsigned i = 0; on && i < NSTREAKS; i++) {
        head[i] = (int)llround((angle / (2 * M_PI) + STREAKS[i].phase / 360) * TURN) & (TURN - 1);
        tail[i] = (int)lround(STREAKS[i].tail * speed / 360 * TURN);
        if (tail[i] < 1)
            tail[i] = 1;
        per[i] = ((uint32_t)KSTEPS << 16) / tail[i];
        radius[i] = (int)lround(STREAKS[i].radius * 256);
        width[i] = (int)lround(STREAKS[i].half_width * 256);
    }
    for (int n = 0; n < nring; n++) {
        int s = 0, e = 0;
        for (uint32_t near = on ? ring[n].streaks : 0; near; near &= near - 1) {
            int i = __builtin_ctz(near);
            int d = (head[i] - ring[n].angle) & (TURN - 1);        /* how far behind the head */
            int k = d < tail[i] ? KSTEPS - (int)((uint32_t)d * per[i] >> 16) : 0, soft = 0;
            if (d > TURN - lead)
                soft = KSTEPS - (TURN - d) * KSTEPS / lead;
            if (soft > k)
                k = soft;
            if (!k)
                continue;
            int hw = width[i] * lut_width[k] / 255;
            if (soft && width[i] * soft / KSTEPS > hw)
                hw = width[i] * soft / KSTEPS;
            int dist = abs((int)ring[n].radius - radius[i]);
            int q = hw + 128 - dist, o = hw + (int)(EDGE_SOFT * 256) - dist;     /* 8.8 px */
            q = q < 0 ? 0 : q > 256 ? 256 : q;
            o = o < 0 ? 0 : o > 256 ? 256 : o;
            q = q * lut_alpha[k] / 256;
            o = o * lut_alpha[k] / 256;
            if (q > s) s = q;
            if (o > e) e = o;
        }
        s = s * gain / 256;                                     /* both now 0..255 */
        e = e * edge_gain / 256;
        int px = ring[n].at % em_w, py = ring[n].at / em_w;
        const uint8_t *from = bg + ((em_y + py) * bg_w + em_x + px) * 3;
        uint8_t *to = under + ring[n].at * 3;
        for (int c = 0; c < 3; c++) {
            unsigned v = div255(from[c] * (255 - e));
            to[c] = div255(v * (255 - s) + STREAK_RGB[c] * s);
        }
    }
}

/* The turning part averaged over the angles from a0 to a1 (radians, clockwise) into `shown`. */
static void blur(double a0, double a1)
{
    int from = (int)lround(a0 / (2 * M_PI) * BINS), to = (int)lround(a1 / (2 * M_PI) * BINS);
    int n = to - from;
    n = n < 1 ? 1 : n > BLUR_MAX ? BLUR_MAX : n;
    uint32_t recip = (65536 + n / 2) / n;

    for (int i = 0; i < nface; i++) {
        /* turned clockwise by a, a pixel shows what was a before it */
        unsigned s = (face[i].bin - to) & (BINS - 1), e = s + n;
        const uint64_t *row = sums + (size_t)face[i].row * (BINS + 1);
        uint64_t v = e <= BINS ? row[e] - row[s] : row[BINS] - row[s] + row[e - BINS];
        uint32_t p = 0;
        for (int c = 0; c < 4; c++)
            p |= (((uint32_t)(v >> 16 * c & 0xFFFF) * recip + 32768) >> 16) << 8 * c;
        shown[face[i].at] = p;
    }
}

/* one pixel of the emblem's square: `shown` over `under`, into the frame */
static void paint(uint32_t at)
{
    uint32_t p = shown[at];
    unsigned a = p >> 24;
    uint8_t rgb[3];
    for (int c = 0; c < 3; c++) {
        unsigned v = (p >> 8 * c & 255) + div255(under[at * 3 + c] * (255 - a));
        rgb[c] = v > 255 ? 255 : v;
    }
    int px = em_x + at % em_w, py = em_y + at / em_w;
    if (scale == 1 && fb.nb == 2) {                             /* the LCD: the short way */
        int x = px - sx, y = py - sy - band_top;
        if (x >= 0 && x < ow && y >= 0 && y < band_rows)
            colour(rgb, frame + (size_t)y * fb.stride + (size_t)(org_x + x) * 2);
    } else {
        put(frame, px, py, rgb);
    }
}

/* the angle (radians) and speed (0..1) at `t` ms after the epoch */
static double angle_at(double t, double *speed)
{
    double u = fmod(t, spin_ms + hold_ms) - hold_ms;
    if (speed)
        *speed = 0;
    if (u < 0)
        return 0;
    u /= spin_ms;
    if (speed)
        *speed = u < .5 ? 4 * u * u : (2 - 2 * u) * (2 - 2 * u);
    return 2 * M_PI * (u < .5 ? 4 * u * u * u : 1 - pow(2 - 2 * u, 3) / 2);
}

/* where the emblem is at `t` ms after the epoch: blurred from a0 to a1, moving at `speed` */
static void angles(double t, double *a0, double *a1, double *speed)
{
    *a1 = *a0 = angle_at(t, speed);
    /* The blur reaches back over SHUTTER frames, but not past the start of the spin (the angle
     * there is 0); a resting frame is sharp. */
    if (fmod(t, spin_ms + hold_ms) >= hold_ms)
        *a0 = angle_at(t - SHUTTER * 1000 / FPS, NULL);
}

static void render(double a0, double a1, double speed)
{
    streaks(a1, speed);
    if (a0 != 0 || a1 != 0)
        blur(a0, a1);
    else                                                /* upright: the emblem as it is */
        for (int i = 0; i < nface; i++)
            shown[face[i].at] = sprite[face[i].at];
    for (int i = 0; i < nface; i++)
        paint(face[i].at);
    for (int i = 0; i < nring; i++)
        paint(ring[i].at);
}

/* the live loop ------------------------------------------------------------------------- */
static int64_t now_ns(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec * INT64_C(1000000000) + t.tv_nsec;
}

static void on_term(int sig)
{
    (void)sig;
    stopped = 1;
}

static const char OVER[] = "drawn over";

/* --early: why nothing may be drawn now, or NULL. OVER may pass; the others are final. */
static const char *must_stop(int fbfd, int active, uint8_t *row)
{
    char tty[16] = "";
    ssize_t n = pread(active, tty, sizeof tty - 1, 0);
    if (n < 4 || strncmp(tty, "tty8", 4) || (tty[4] && tty[4] != '\n'))
        return "left tty8";
    if (band_top > 0) {             /* the picture row above the band must still be there */
        size_t len = (size_t)ow * fb.nb;
        int py = (sy + band_top - 1) / scale;
        off_t at = fb.origin + (off_t)(org_y + band_top - 1) * fb.stride + (off_t)org_x * fb.nb;
        uint8_t want[4];
        if (pread(fbfd, row, len, at) != (ssize_t)len)
            return "can't read the screen";
        for (int x = 0; x < ow; x++) {
            colour(bg + (py * bg_w + (sx + x) / scale) * 3, want);
            if (memcmp(row + (size_t)x * fb.nb, want, fb.nb))
                return OVER;
        }
    }
    return NULL;
}

static int put_band(int fbfd)
{
    size_t len = (size_t)band_rows * fb.stride, done = 0;
    off_t at = fb.origin + (off_t)(org_y + band_top) * fb.stride;
    while (done < len) {                /* one write: the LCD's driver flushes after each */
        ssize_t n = pwrite(fbfd, frame + done, len - done, at + done);
        if (n <= 0)
            return 0;
        done += n;
    }
    return 1;
}

static void query(int fd, const char *path)
{
    struct fb_var_screeninfo v;
    struct fb_fix_screeninfo f;
    if (ioctl(fd, FBIOGET_VSCREENINFO, &v) || ioctl(fd, FBIOGET_FSCREENINFO, &f))
        die("%s: not a framebuffer", path);
    fb.width = v.xres, fb.height = v.yres, fb.bpp = v.bits_per_pixel, fb.stride = f.line_length;
    fb.nb = fb.bpp / 8;
    fb.off[0] = v.red.offset, fb.off[1] = v.green.offset, fb.off[2] = v.blue.offset;
    fb.len[0] = v.red.length, fb.len[1] = v.green.length, fb.len[2] = v.blue.length;
    fb.origin = (long)v.yoffset * fb.stride + (long)v.xoffset * fb.bpp / 8;
}

static void check_geometry(void)
{
    if ((fb.bpp != 16 && fb.bpp != 24 && fb.bpp != 32) || fb.width < 1 || fb.width > 16384
            || fb.height < 1 || fb.height > 16384 || fb.stride < fb.width * fb.nb
            || fb.stride > 1 << 17)
        die("unsupported screen%s", "");
    for (int c = 0; c < 3; c++)
        if (fb.len[c] > 8 || fb.off[c] + fb.len[c] > fb.bpp)
            die("unsupported colour layout%s", "");
}

int main(int argc, char **argv)
{
    const char *dev = NULL, *data = NULL, *pidfile = NULL, *raw = NULL, *out = NULL;
    const char *why = "time's up";
    double epoch = -1, at = 0, seconds = 130;
    int repeat = 1, fbfd = -1, active = -1;
    int64_t started = now_ns();

    for (int i = 1; i < argc; i++) {
        const char *o = argv[i];
        if (!strcmp(o, "--early")) { early = 1; continue; }
        if (i + 1 >= argc)
            die("bad option %s", o);
        const char *a = argv[++i];
        if (!strcmp(o, "--fb")) dev = a;
        else if (!strcmp(o, "--data")) data = a;
        else if (!strcmp(o, "--pidfile")) pidfile = a;
        else if (!strcmp(o, "--raw")) raw = a;
        else if (!strcmp(o, "--out")) out = a;
        else if (!strcmp(o, "--epoch")) epoch = atof(a);
        else if (!strcmp(o, "--at")) at = atof(a);
        else if (!strcmp(o, "--seconds")) seconds = atof(a);
        else if (!strcmp(o, "--repeat")) repeat = atoi(a);
        else die("unknown option %s", o);
    }
    if (early)
        kmsg = open("/dev/kmsg", O_WRONLY | O_CLOEXEC);
    if (epoch < 0)
        epoch = started / 1000000;
    if (!data || (!dev && !raw) || (raw && !out))
        die("needs --data, and --fb or --raw with --out%s", "");
    if (early) {
        active = open("/sys/class/tty/tty0/active", O_RDONLY | O_CLOEXEC);
        if (active < 0)
            die("can't tell which console is in front%s", "");
    }
    load(data);

    if (raw) {
        if (sscanf(raw, "%dx%dx%dx%d", &fb.width, &fb.height, &fb.bpp, &fb.stride) != 4)
            die("bad --raw %s", raw);
        fb.nb = fb.bpp / 8;
        fb.off[0] = fb.bpp == 16 ? 11 : 16, fb.off[1] = fb.bpp == 16 ? 5 : 8, fb.off[2] = 0;
        fb.len[0] = fb.len[2] = fb.bpp == 16 ? 5 : 8, fb.len[1] = fb.bpp == 16 ? 6 : 8;
    } else {
        fbfd = open(dev, O_RDWR | O_CLOEXEC);
        if (fbfd < 0)
            die("can't open %s", dev);
        query(fbfd, dev);
    }
    if (pidfile) {                      /* before the slow part: the boot waits for this */
        int fd = open(pidfile, O_WRONLY | O_TRUNC | O_CLOEXEC);
        if (fd >= 0) {
            dprintf(fd, "%ld %lld\n", (long)getpid(), (long long)epoch);
            close(fd);
        }
    }
    check_geometry();
    layout();
    prepare();
    for (int i = 0; i < em_w * em_h; i++)               /* all of it once: what never changes */
        paint(i);

    if (raw) {
        double a0, a1, speed;
        angles(at, &a0, &a1, &speed);
        int64_t t0 = now_ns();
        for (int i = 0; i < repeat; i++)
            render(a0, a1, speed);
        printf("rendered in %.2f ms\n", (now_ns() - t0) / 1e6 / (repeat > 0 ? repeat : 1));
        size_t len = (size_t)fb.stride * fb.height, top = (size_t)(org_y + band_top) * fb.stride;
        uint8_t *screen = alloc(len);
        memcpy(screen + top, frame, (size_t)band_rows * fb.stride);
        FILE *f = fopen(out, "wb");
        if (!f || fwrite(screen, 1, len, f) != len || fclose(f))
            die("can't write %s", out);
        free(screen);
        return 0;
    }

    uint8_t *row = alloc(fb.stride);
    if (early)
        say("spinning on %s", dev);
    struct sigaction sa = { .sa_handler = on_term };       /* no SA_RESTART: wake from sleep */
    sigaction(SIGTERM, &sa, NULL);

    int64_t start = (int64_t)(epoch * 1000000), written = 0, over = 0;
    int resting = 0;
    while (!stopped) {
        int64_t now = now_ns();
        if (now - started >= seconds * 1e9)
            break;
        double t = now > start ? (now - start) / 1e6 : 0, a0, a1, speed;
        angles(t, &a0, &a1, &speed);
        int still = a0 == 0 && a1 == 0 && speed <= MIN_SPEED;
        if (!(still && resting) || now - written >= STILL_MS * INT64_C(1000000)) {
            if (!(still && resting))
                render(a0, a1, speed);
            resting = still;
            const char *no = early ? must_stop(fbfd, active, row) : NULL;
            if (no) {
                if (!over)
                    over = now;
                if (no != OVER || now - over >= OVER_MS * INT64_C(1000000)) {
                    why = no;
                    break;
                }
                resting = 0;                            /* look again at the next frame */
            } else {
                over = 0;
                if (!put_band(fbfd)) {
                    why = "framebuffer gone";
                    break;
                }
                written = now;
            }
        }
        /* the next thirtieth of a second from the epoch; late frames are skipped */
        int64_t k = (int64_t)floor((now_ns() - start) * (double)FPS / 1e9) + 1;
        int64_t next = start + (k * INT64_C(1000000000) + FPS - 1) / FPS;
        struct timespec until = { next / 1000000000, next % 1000000000 };
        clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &until, NULL);
    }
    if (early)
        say("stopped: %s", stopped ? "SIGTERM" : why);
    return 0;
}

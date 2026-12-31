// Included in the fuzz driver, which ignores all results. Print them, with a
// checksum of each picture. EAGAIN only says that a call has to be repeated.
#include <inttypes.h>
#include <stdio.h>

static int trace(const char *call, int err) {
    if (err != DAV1D_ERR(EAGAIN))
        printf("%s %d\n", call, err);
    return err;
}

static int trace_picture(Dav1dContext *c, Dav1dPicture *pic) {
    int err = trace("picture", dav1d_get_picture(c, pic));
    if (err)
        return err;
    const Dav1dPictureParameters *p = &pic->p;
    uint64_t hash = 0xcbf29ce484222325; // FNV-1a
    for (int plane = 0; plane < (p->layout == DAV1D_PIXEL_LAYOUT_I400 ? 1 : 3); plane++) {
        int half_w = plane && p->layout != DAV1D_PIXEL_LAYOUT_I444;
        int half_h = plane && p->layout == DAV1D_PIXEL_LAYOUT_I420;
        int bytes = ((p->w + half_w) >> half_w) * (p->bpc > 8 ? 2 : 1);
        const uint8_t *row = pic->data[plane];
        for (int y = (p->h + half_h) >> half_h; y > 0; y--, row += pic->stride[plane > 0])
            for (int x = 0; x < bytes; x++)
                hash = (hash ^ row[x]) * 0x100000001b3;
    }
    printf("%dx%d %d bits, %016" PRIx64 "\n", p->w, p->h, p->bpc, hash);
    return 0;
}

#define dav1d_version() puts(dav1d_version())
#define dav1d_open(c, s) trace("open", dav1d_open(c, s))
#define dav1d_parse_sequence_header(h, p, n) \
    trace("header", dav1d_parse_sequence_header(h, p, n))
#define dav1d_send_data(c, d) trace("data", dav1d_send_data(c, d))
#define dav1d_get_picture(c, p) trace_picture(c, p)

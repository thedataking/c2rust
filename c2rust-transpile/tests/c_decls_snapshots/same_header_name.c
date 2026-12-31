#include "a/util.h"
#include "b/util.h"

int use(struct a *a, struct b *b) { return a->x + get_b(b); }

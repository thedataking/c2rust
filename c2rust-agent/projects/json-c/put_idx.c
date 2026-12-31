#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include "arraylist.h"

static int frees;

static void release(void *p) {
    frees++;
}

int main(void) {
    int a, b;
    struct array_list *list = array_list_new2(release, 1);
    if (!list)
        return 1;
    // Grow through a gap, reinsert the same pointer, replace it, then fail.
    void *values[] = {&a, &a, &b, &a};
    for (int i = 0; i < 4; i++) {
        errno = 0;
        int result = array_list_put_idx(list, i == 3 ? SIZE_MAX : 2, values[i]);
        printf("%d %d %zu %zu %d", result, errno, list->length, list->size, frees);
        for (size_t j = 0; j < list->length; j++) {
            void *p = list->array[j];
            putchar(!p ? '-' : p == &a ? 'a' : p == &b ? 'b' : '?');
        }
        putchar('\n');
    }
    array_list_free(list);
    printf("%d\n", frees);
    return 0;
}

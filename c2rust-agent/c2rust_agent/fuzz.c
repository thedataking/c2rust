#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

int LLVMFuzzerTestOneInput(const uint8_t *, size_t);

int main(int argc, char **argv) {
    if (argc != 2 || !freopen(argv[1], "rb", stdin) || fseek(stdin, 0, SEEK_END))
        return 1;
    long size = ftell(stdin);
    if (size < 0 || fseek(stdin, 0, SEEK_SET))
        return 1;
    uint8_t *data = malloc(size ? size : 1);
    if (!data || fread(data, 1, size, stdin) != (size_t)size)
        return 1;
    int status = LLVMFuzzerTestOneInput(data, size);
    free(data);
    return fflush(stdout) || ferror(stdout) ? 1 : status;
}

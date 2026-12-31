//! reorganize_definitions, emit_build_files
#include "barrier.h"

int round_trip(int value) {
    compiler_barrier();
    return value;
}

// The templates don't mention their operands.
long unused_operands(long a, long b) {
    __asm__("" : "+r"(a));
    __asm__("" : "+m"(b));
    __asm__ volatile("nop" : : "m"(b));
    return a - b;
}

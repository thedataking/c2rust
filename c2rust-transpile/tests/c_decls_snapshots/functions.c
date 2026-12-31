#include "hdr.h"

#define DEF2(a, b)                          \
    static int a(int x) { return x + 1; }   \
    static int b(int x) { return x - 1; }

// Declare the last function first so the AST order differs from the macro.
static int dec(int);

// Both functions come from this invocation.
DEF2(inc, dec)

// The macro goes on after the function, up to the semicolon at each use.
#define DEF(name) int name(void) { return 1; } extern int unused

// Comment for one.
DEF(one);

// Comment for two.
DEF(two);

int use(int x) { return inc(x) + dec(x) + from_header(x); }

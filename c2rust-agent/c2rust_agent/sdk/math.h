// Avoid the macOS SDK's dead long double branches (translated as f128).
// Expat passes float to isnan, json-c passes double to both macros.
#include_next <math.h>
#undef isnan
#undef isinf
#define isnan(x) __builtin_isnan(x)
#define isinf(x) __inline_isinfd(x)

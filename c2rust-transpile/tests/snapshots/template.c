#ifdef BITDEPTH
#define JOIN_(a, b) a##b
#define JOIN(a, b) JOIN_(a, b)
int JOIN(apply_, BITDEPTH)(void) { return BITDEPTH; }
#endif

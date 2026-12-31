#include <errno.h>
#include <inttypes.h>
#include <stdio.h>
#include "expat.h"

static void XMLCALL context(void *parser, const char *name, const char **attrs) {
    int64_t offset = -1;
    uint64_t size = 0;
    errno = 0;
    const char *p = XML_GetInputContext64(parser, &offset, &size);
    printf("%d %d %" PRId64 " %" PRIu64 "\n", p != NULL, errno, offset, size);
    if (p)
        fwrite(p, 1, size, stdout);
    putchar('\n');
}

int main(void) {
    XML_Parser parser = XML_ParserCreate(NULL);
    if (!parser)
        return 1;
    XML_UseParserAsHandlerArg(parser);
    XML_SetStartElementHandler(parser, context);
    int ok = XML_Parse(parser, "<a><", 4, 0) && XML_Parse(parser, "b/></a>", 7, 1);
    context(parser, NULL, NULL); // Outside a handler, the outputs stay untouched.
    XML_ParserFree(parser);
    return !ok;
}

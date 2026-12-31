// Included before each UTF-8 fuzz target. The targets use the parser itself
// as user data. Keep their salt, parsing loop, stop decisions and resets.
#include <inttypes.h>
#include <stdio.h>
#include <string.h>
#include "expat.h"

// Installing declaration handlers can change when Expat reaches its memory
// limit. Exercise the original handler set too, in the same process.
static int extra_handlers;
static int fuzz(const uint8_t *, size_t);

int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size) {
    extra_handlers = 0;
    int status = fuzz(data, size);
    if (status)
        return status;
    puts("extra handlers");
    extra_handlers = 1;
    return fuzz(data, size);
}

#define LLVMFuzzerTestOneInput fuzz

// Lengths distinguish embedded newlines, empty strings and missing fields.
static void field(const char *s, size_t len) {
    printf("%zu:", len);
    fwrite(s, 1, len, stdout);
}

static void string(const char *s) {
    if (s)
        field(s, strlen(s));
    else
        putchar('~');
}

static void position(XML_Parser p) {
    printf("byte %" PRId64 " line %" PRIu64 " column %" PRIu64 " bytes %" PRIu64,
           XML_GetCurrentByteIndex64(p), XML_GetCurrentLineNumber64(p),
           XML_GetCurrentColumnNumber64(p), XML_GetCurrentByteCount64(p));
}

static void event(XML_Parser p, const char *name) {
    // Exercise both output arguments of the original int-sized API.
    int offset = -1, size = -1;
    const char *context = XML_GetInputContext(p, &offset, &size);
    printf("%s ", name);
    position(p);
    printf(" context %d %d %d ", context != NULL, offset, size);
}

// Forward the three callbacks installed by the original targets.
static XML_StartElementHandler on_start;
static XML_EndElementHandler on_end;
static XML_CharacterDataHandler on_text;

static void XMLCALL trace_start(void *p, const char *name, const char **attrs) {
    event(p, "start");
    string(name);
    for (const char **a = attrs; *a; ++a)
        string(*a);
    putchar('\n');
    on_start(p, name, attrs);
}

static void XMLCALL trace_end(void *p, const char *name) {
    event(p, "end");
    string(name);
    putchar('\n');
    on_end(p, name);
}

static void XMLCALL trace_text(void *p, const char *s, int len) {
    event(p, "text");
    field(s, len);
    putchar('\n');
    on_text(p, s, len);
}

static void XMLCALL trace_default(void *p, const char *s, int len) {
    event(p, "default");
    field(s, len);
    putchar('\n');
}

static void XMLCALL comment(void *p, const char *s) {
    event(p, "comment");
    string(s);
    putchar('\n');
}

static void XMLCALL instruction(void *p, const char *target, const char *data) {
    event(p, "instruction");
    string(target);
    string(data);
    putchar('\n');
}

static void XMLCALL cdata(void *p) {
    event(p, "cdata");
    putchar('\n');
}

static void XMLCALL end_cdata(void *p) {
    event(p, "end-cdata");
    putchar('\n');
}

static void XMLCALL start_ns(void *p, const char *prefix, const char *uri) {
    event(p, "namespace");
    string(prefix);
    string(uri);
    putchar('\n');
}

static void XMLCALL end_ns(void *p, const char *prefix) {
    event(p, "end-namespace");
    string(prefix);
    putchar('\n');
}

static void XMLCALL xml_decl(void *p, const char *version, const char *encoding,
                             int standalone) {
    event(p, "xml");
    string(version);
    string(encoding);
    printf("%d\n", standalone);
}

static void XMLCALL doctype(void *p, const char *name, const char *system_id,
                            const char *public_id, int internal_subset) {
    event(p, "doctype");
    string(name);
    string(system_id);
    string(public_id);
    printf("%d\n", internal_subset);
}

static void XMLCALL end_doctype(void *p) {
    event(p, "end-doctype");
    putchar('\n');
}

static void model(const XML_Content *content) {
    printf("(%d %d ", content->type, content->quant);
    string(content->name);
    for (unsigned i = 0; i < content->numchildren; ++i)
        model(&content->children[i]);
    putchar(')');
}

static void XMLCALL element(void *p, const char *name, XML_Content *content) {
    event(p, "element");
    string(name);
    model(content);
    putchar('\n');
    XML_FreeContentModel(p, content);
}

static void XMLCALL attlist(void *p, const char *element_name, const char *attr,
                            const char *type, const char *value, int required) {
    event(p, "attlist");
    string(element_name);
    string(attr);
    string(type);
    string(value);
    printf("%d\n", required);
}

static void identifiers(const char *base, const char *system_id,
                        const char *public_id) {
    string(base);
    string(system_id);
    string(public_id);
}

static void XMLCALL notation(void *p, const char *name, const char *base,
                             const char *system_id, const char *public_id) {
    event(p, "notation");
    string(name);
    identifiers(base, system_id, public_id);
    putchar('\n');
}

static void XMLCALL entity(void *p, const char *name, int parameter,
                           const char *value, int len, const char *base,
                           const char *system_id, const char *public_id,
                           const char *notation_name) {
    event(p, "entity");
    string(name);
    printf("%d ", parameter);
    if (value)
        field(value, len);
    else
        putchar('~');
    identifiers(base, system_id, public_id);
    string(notation_name);
    putchar('\n');
}

// Expat calls this instead of the general declaration handler for NDATA.
static void XMLCALL unparsed(void *p, const char *name, const char *base,
                             const char *system_id, const char *public_id,
                             const char *notation_name) {
    event(p, "unparsed");
    string(name);
    identifiers(base, system_id, public_id);
    string(notation_name);
    putchar('\n');
}

static int XMLCALL external(XML_Parser p, const char *context, const char *base,
                            const char *system_id, const char *public_id) {
    event(p, "external");
    string(context);
    identifiers(base, system_id, public_id);
    putchar('\n');
    return XML_STATUS_OK; // Leave external resources unread.
}

static void XMLCALL skipped(void *p, const char *name, int parameter) {
    event(p, "skipped");
    string(name);
    printf("%d\n", parameter);
}

static int XMLCALL not_standalone(void *p) {
    event(p, "not-standalone");
    putchar('\n');
    return XML_STATUS_OK;
}

static int XMLCALL unknown_encoding(void *p, const char *name, XML_Encoding *info) {
    (void)info;
    event(p, "unknown-encoding");
    string(name);
    putchar('\n');
    return XML_STATUS_ERROR; // Keep rejecting unsupported encodings.
}

static void handlers(XML_Parser p, XML_StartElementHandler first,
                     XML_EndElementHandler last) {
    on_start = first;
    on_end = last;
    XML_SetElementHandler(p, trace_start, trace_end);
    if (!extra_handlers)
        return;

    XML_SetCommentHandler(p, comment);
    XML_SetProcessingInstructionHandler(p, instruction);
    XML_SetCdataSectionHandler(p, cdata, end_cdata);
    XML_SetNamespaceDeclHandler(p, start_ns, end_ns);
    XML_SetXmlDeclHandler(p, xml_decl);
    XML_SetDoctypeDeclHandler(p, doctype, end_doctype);
    XML_SetElementDeclHandler(p, element);
    XML_SetAttlistDeclHandler(p, attlist);
    XML_SetNotationDeclHandler(p, notation);
    XML_SetEntityDeclHandler(p, entity);
    XML_SetUnparsedEntityDeclHandler(p, unparsed);
    XML_SetExternalEntityRefHandler(p, external);
    XML_SetSkippedEntityHandler(p, skipped);
    XML_SetNotStandaloneHandler(p, not_standalone);
    XML_SetUnknownEncodingHandler(p, unknown_encoding, p);
    // The plain default handler would suppress internal entity expansion.
    XML_SetDefaultHandlerExpand(p, trace_default);
}

static enum XML_Status result(XML_Parser p, enum XML_Status status) {
    enum XML_Error error = XML_GetErrorCode(p);
    printf("status %d error %d ", status, error);
    string(XML_ErrorString(error));
    putchar(' ');
    position(p);
    putchar('\n');
    return status;
}

#define XML_SetElementHandler handlers
#define XML_SetCharacterDataHandler(p, text) \
    (on_text = text, XML_SetCharacterDataHandler(p, trace_text))
#define XML_Parse(p, data, len, final) result(p, XML_Parse(p, data, len, final))
#define XML_ParseBuffer(p, len, final) result(p, XML_ParseBuffer(p, len, final))

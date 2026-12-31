// Record the parsed values before the fuzzers modify them and the final
// arrays, objects and copies that the fuzzers release.
#include <stdio.h>
#include "json.h"

static json_object *trace(json_object *obj) {
    puts(json_object_to_json_string(obj));
    return obj;
}

#define json_tokener_parse(s) trace(json_tokener_parse(s))
#define json_tokener_parse_ex(tok, s, len) trace(json_tokener_parse_ex(tok, s, len))
#define json_object_put(obj) json_object_put(trace(obj))

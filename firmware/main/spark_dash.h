#pragma once
// Optional sparkDash model/inference line (protocol v3, docs/protocol.md).
//
// Wire format, 10 space-separated tokens:
//   dash <state> <decode_x10> <prefill_x10> <running> <waiting>
//        <slots_active> <slots_total> <kv_pct> <model>
// state is ok, err or off; numeric fields are base-10 integers or "-";
// decode/prefill are tok/s x 10; model is one token of at most
// SPARK_DASH_MODEL_MAX characters (A-Z a-z 0-9 . _ : / -) or "-".
// The line is fresh for SPARK_DASH_STALE_MS; the UI hides the model strip
// when the line is absent, off, err, malformed or stale.

#include <stdbool.h>
#include <stdint.h>

#include "spark_data.h"

#ifdef __cplusplus
extern "C" {
#endif

#define SPARK_DASH_STALE_MS  10000
#define SPARK_DASH_MODEL_MAX 48

typedef enum { DASH_NONE = 0, DASH_OFF, DASH_ERR, DASH_OK } dash_state_t;

typedef struct {
    bool        valid;
    dash_state_t state;
    int32_t     decode_x10, prefill_x10;   // tok/s x 10, or SPARK_UNKNOWN
    int32_t     running, waiting;          // requests / slots, or SPARK_UNKNOWN
    int32_t     slots_active, slots_total; // slots, or SPARK_UNKNOWN
    int32_t     kv_pct;                    // 0-100, or SPARK_UNKNOWN
    char        model[SPARK_DASH_MODEL_MAX + 1]; // "" when unknown
    uint64_t    fed_ms;
} spark_dash_t;

extern spark_dash_t g_dash;   // written only under display_lock()

// Parse a tokenized `dash` line (argv[0] == "dash", 10 tokens) and, if every
// field is well-formed, commit it to g_dash. On failure g_dash is untouched
// and *why names the offending field. Caller holds display_lock().
int spark_dash_apply_args(int argc, char **argv, const char **why);

uint32_t spark_dash_age_ms(void);              // saturates at UINT32_MAX; UINT32_MAX if invalid
void spark_dash_clear(void);                   // invalid, state none, all fields unknown
const char *spark_dash_state_name(dash_state_t state); // "none", "off", "err", "ok"
void spark_dash_demo(void);                    // synthetic line for bench QA (`demo`)

#ifdef __cplusplus
}
#endif

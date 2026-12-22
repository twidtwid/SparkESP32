#include "spark_dash.h"

#include <ctype.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void reset_fields(spark_dash_t *s)
{
    s->decode_x10 = s->prefill_x10 = SPARK_UNKNOWN;
    s->running = s->waiting = SPARK_UNKNOWN;
    s->slots_active = s->slots_total = SPARK_UNKNOWN;
    s->kv_pct = SPARK_UNKNOWN;
    s->model[0] = '\0';
}

spark_dash_t g_dash = {
    .valid = false, .state = DASH_NONE,
    .decode_x10 = SPARK_UNKNOWN, .prefill_x10 = SPARK_UNKNOWN,
    .running = SPARK_UNKNOWN, .waiting = SPARK_UNKNOWN,
    .slots_active = SPARK_UNKNOWN, .slots_total = SPARK_UNKNOWN,
    .kv_pct = SPARK_UNKNOWN,
};

void spark_dash_clear(void)
{
    spark_dash_t s;
    memset(&s, 0, sizeof(s));
    s.state = DASH_NONE;
    reset_fields(&s);
    g_dash = s;
}

uint32_t spark_dash_age_ms(void)
{
    if (!g_dash.valid) return UINT32_MAX;
    uint64_t age = spark_uptime_ms() - g_dash.fed_ms;
    return age > UINT32_MAX ? UINT32_MAX : (uint32_t)age;
}

const char *spark_dash_state_name(dash_state_t state)
{
    static const char *const names[] = {"none", "off", "err", "ok"};
    return names[state];
}

static int fail(const char **why, const char *field)
{
    if (why) *why = field;
    return -1;
}

// Strict integer field: the whole token must be a number in [lo, hi], or "-".
static bool parse_field(const char *tok, int32_t lo, int32_t hi, int32_t *out)
{
    if (strcmp(tok, "-") == 0) { *out = SPARK_UNKNOWN; return true; }
    char *end;
    errno = 0;
    long v = strtol(tok, &end, 10);
    if (errno || end == tok || *end || v < lo || v > hi) return false;
    *out = (int32_t)v;
    return true;
}

static bool valid_model_char(char c)
{
    return isalnum((unsigned char)c) || c == '.' || c == '_' || c == ':' || c == '/' || c == '-';
}

// Model token: "-" = unknown, otherwise allowed chars only; longer than
// SPARK_DASH_MODEL_MAX is truncated so the struct is always bounded.
static bool parse_model(const char *tok, char *out)
{
    out[0] = '\0';
    if (strcmp(tok, "-") == 0) return true;
    if (!*tok) return false;
    for (const char *c = tok; *c; c++)
        if (!valid_model_char(*c)) return false;
    size_t n = strlen(tok);
    if (n > SPARK_DASH_MODEL_MAX) n = SPARK_DASH_MODEL_MAX;
    memcpy(out, tok, n);
    out[n] = '\0';
    return true;
}

int spark_dash_apply_args(int argc, char **argv, const char **why)
{
    if (argc != 10 || strcmp(argv[0], "dash") != 0)
        return fail(why, "expected 9 fields");

    spark_dash_t s;
    memset(&s, 0, sizeof(s));
    reset_fields(&s);

    if (strcmp(argv[1], "ok") == 0)       s.state = DASH_OK;
    else if (strcmp(argv[1], "err") == 0) s.state = DASH_ERR;
    else if (strcmp(argv[1], "off") == 0) s.state = DASH_OFF;
    else return fail(why, "state");

    if (!parse_field(argv[2], 0, 1000000, &s.decode_x10))   return fail(why, "decode");
    if (!parse_field(argv[3], 0, 1000000, &s.prefill_x10))  return fail(why, "prefill");
    if (!parse_field(argv[4], 0, 10000, &s.running))        return fail(why, "running");
    if (!parse_field(argv[5], 0, 10000, &s.waiting))        return fail(why, "waiting");
    if (!parse_field(argv[6], 0, 10000, &s.slots_active))   return fail(why, "slots_active");
    if (!parse_field(argv[7], 0, 10000, &s.slots_total))    return fail(why, "slots_total");
    if (!parse_field(argv[8], 0, 100, &s.kv_pct))           return fail(why, "kv");
    if (!parse_model(argv[9], s.model))                     return fail(why, "model");

    s.valid = true;
    s.fed_ms = spark_uptime_ms();
    g_dash = s;
    return 0;
}

void spark_dash_demo(void)
{
    spark_dash_t s;
    memset(&s, 0, sizeof(s));
    s.valid = true;
    s.state = DASH_OK;
    s.decode_x10 = 421;
    s.prefill_x10 = 12345;
    s.running = 1;
    s.waiting = 0;
    s.slots_active = 1;
    s.slots_total = 4;
    s.kv_pct = 35;
    snprintf(s.model, sizeof(s.model), "%s", "qwen3-coder-30b");
    s.fed_ms = spark_uptime_ms();
    g_dash = s;
}

// Host tests for the firmware's protocol v3 sparkDash line parser
// (firmware/main/spark_dash.c). Built and run by `make check`; no ESP-IDF needed.
#include <stdio.h>
#include <string.h>

#include "spark_dash.h"

int64_t g_fake_us;
static int failures, total;

// split like esp_console does for these inputs (no quoting needed here)
static int split(char *line, char **argv, int max)
{
    int n = 0;
    for (char *t = strtok(line, " "); t && n < max; t = strtok(NULL, " ")) argv[n++] = t;
    return n;
}

static int apply(const char *text, const char **why)
{
    char buf[512];
    char *argv[20];
    snprintf(buf, sizeof buf, "%s", text);
    return spark_dash_apply_args(split(buf, argv, 20), argv, why);
}

#define CHECK(cond, ...) do { total++; if (!(cond)) { failures++; \
    printf("FAIL %s:%d: ", __FILE__, __LINE__); printf(__VA_ARGS__); printf("\n"); } } while (0)

static void accepts(const char *line)
{
    const char *why = NULL;
    CHECK(apply(line, &why) == 0, "rejected (%s): %s", why ? why : "?", line);
}

static void rejects(const char *line, const char *want_why)
{
    spark_dash_t before = g_dash;
    const char *why = NULL;
    int rc = apply(line, &why);
    CHECK(rc != 0, "accepted: %s", line);
    CHECK(rc == 0 || (why && strcmp(why, want_why) == 0), "why=%s want %s: %s",
          why ? why : "(null)", want_why, line);
    CHECK(memcmp(&before, &g_dash, sizeof before) == 0, "state changed on reject: %s", line);
}

int main(void)
{
    // ---- before any line, the strip data is invalid and every field unknown
    CHECK(!g_dash.valid && g_dash.state == DASH_NONE && spark_dash_age_ms() == UINT32_MAX,
          "unfed state");
    CHECK(g_dash.decode_x10 == SPARK_UNKNOWN && g_dash.prefill_x10 == SPARK_UNKNOWN &&
          g_dash.running == SPARK_UNKNOWN && g_dash.waiting == SPARK_UNKNOWN &&
          g_dash.slots_active == SPARK_UNKNOWN && g_dash.slots_total == SPARK_UNKNOWN &&
          g_dash.kv_pct == SPARK_UNKNOWN && g_dash.model[0] == '\0', "unfed fields");
    CHECK(strcmp(spark_dash_state_name(DASH_NONE), "none") == 0 &&
          strcmp(spark_dash_state_name(DASH_OFF), "off") == 0 &&
          strcmp(spark_dash_state_name(DASH_ERR), "err") == 0 &&
          strcmp(spark_dash_state_name(DASH_OK), "ok") == 0, "state names");

    // ---- a full ok line from the agent
    g_fake_us = 5000000;
    accepts("dash ok 421 12345 1 0 1 4 35 org/model");
    CHECK(g_dash.valid && g_dash.state == DASH_OK, "ok valid/state");
    CHECK(g_dash.decode_x10 == 421 && g_dash.prefill_x10 == 12345, "rates");
    CHECK(g_dash.running == 1 && g_dash.waiting == 0, "queue");
    CHECK(g_dash.slots_active == 1 && g_dash.slots_total == 4 && g_dash.kv_pct == 35, "slots/kv");
    CHECK(strcmp(g_dash.model, "org/model") == 0, "model = %s", g_dash.model);
    CHECK(g_dash.fed_ms == 5000 && spark_dash_age_ms() == 0, "fed_ms/age");

    // ---- err and off lines, with every field unknown, are valid
    accepts("dash err - - - - - - - -");
    CHECK(g_dash.valid && g_dash.state == DASH_ERR, "err valid/state");
    CHECK(g_dash.decode_x10 == SPARK_UNKNOWN && g_dash.prefill_x10 == SPARK_UNKNOWN &&
          g_dash.running == SPARK_UNKNOWN && g_dash.waiting == SPARK_UNKNOWN &&
          g_dash.slots_active == SPARK_UNKNOWN && g_dash.slots_total == SPARK_UNKNOWN &&
          g_dash.kv_pct == SPARK_UNKNOWN && g_dash.model[0] == '\0', "err unknowns");
    accepts("dash off - - - - - - - -");
    CHECK(g_dash.valid && g_dash.state == DASH_OFF, "off valid/state");
    accepts("dash off 0 0 0 0 0 0 0 -");
    CHECK(g_dash.state == DASH_OFF && g_dash.decode_x10 == 0 && g_dash.kv_pct == 0 &&
          g_dash.model[0] == '\0', "off numeric zeros");

    // ---- partial unknowns, boundary values, all allowed model characters
    accepts("dash ok 0 - 0 - 0 - 0 a.b_c:d/e-f");
    CHECK(g_dash.decode_x10 == 0 && g_dash.prefill_x10 == SPARK_UNKNOWN &&
          g_dash.slots_total == SPARK_UNKNOWN && strcmp(g_dash.model, "a.b_c:d/e-f") == 0,
          "partial unknowns/model chars");
    accepts("dash ok 1000000 1000000 10000 10000 10000 10000 100 -");
    CHECK(g_dash.decode_x10 == 1000000 && g_dash.prefill_x10 == 1000000 &&
          g_dash.running == 10000 && g_dash.kv_pct == 100 && g_dash.model[0] == '\0',
          "max boundaries");

    // ---- a model longer than the bounded buffer is truncated, not rejected
    char longline[256];
    snprintf(longline, sizeof longline,
             "dash ok 1 2 3 4 5 6 7 %s", "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789");
    accepts(longline);
    CHECK(strlen(g_dash.model) == SPARK_DASH_MODEL_MAX, "model length %zu", strlen(g_dash.model));
    CHECK(strncmp(g_dash.model, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUV", SPARK_DASH_MODEL_MAX) == 0,
          "model truncation prefix");
    CHECK(strcmp(g_dash.model, longline + strlen("dash ok 1 2 3 4 5 6 7 "))
          != 0, "long model must be truncated");

    // ---- rejects are all-or-nothing and name the offending field
    accepts("dash ok 421 12345 1 0 1 4 35 org/model");
    rejects("dash ok 421 12345 1 0 1 4 35", "expected 9 fields");
    rejects("dash ok 421 12345 1 0 1 4 35 org/model extra", "expected 9 fields");
    rejects("dashes ok 421 12345 1 0 1 4 35 org/model", "expected 9 fields");
    rejects("dash bogus 421 12345 1 0 1 4 35 org/model", "state");
    rejects("dash ok -1 12345 1 0 1 4 35 org/model", "decode");
    rejects("dash ok 1000001 12345 1 0 1 4 35 org/model", "decode");
    rejects("dash ok 0x10 12345 1 0 1 4 35 org/model", "decode");
    rejects("dash ok 5x 12345 1 0 1 4 35 org/model", "decode");
    rejects("dash ok 421 1000001 1 0 1 4 35 org/model", "prefill");
    rejects("dash ok 421 12345 10001 0 1 4 35 org/model", "running");
    rejects("dash ok 421 12345 1 -1 1 4 35 org/model", "waiting");
    rejects("dash ok 421 12345 1 0 10001 4 35 org/model", "slots_active");
    rejects("dash ok 421 12345 1 0 1 xx 35 org/model", "slots_total");
    rejects("dash ok 421 12345 1 0 1 4 101 org/model", "kv");
    rejects("dash ok 421 12345 1 0 1 4 35 bad$model", "model");
    rejects("dash ok 421 12345 1 0 1 4 35 bad\u00e9model", "model");

    // ---- freshness expires after SPARK_DASH_STALE_MS, including across the 32-bit ms wrap
    g_fake_us = 5000000;
    accepts("dash ok 421 12345 1 0 1 4 35 org/model");
    g_fake_us += (int64_t)SPARK_DASH_STALE_MS * 1000 - 1000;
    CHECK(spark_dash_age_ms() == SPARK_DASH_STALE_MS - 1, "age just under stale = %u",
          (unsigned)spark_dash_age_ms());
    g_fake_us += 1000;
    CHECK(spark_dash_age_ms() == SPARK_DASH_STALE_MS, "age at stale = %u",
          (unsigned)spark_dash_age_ms());
    CHECK(spark_dash_age_ms() >= SPARK_DASH_STALE_MS, "stale boundary");
    g_fake_us += 1000;
    CHECK(spark_dash_age_ms() == SPARK_DASH_STALE_MS + 1, "age past stale");

    g_fake_us = (int64_t)UINT32_MAX * 1000 - 1000000;      // 1 s before the 32-bit ms wrap
    accepts("dash ok 1 2 3 4 5 6 7 m");
    g_fake_us += 3000000;                                  // 2 s after it
    CHECK(spark_dash_age_ms() == 3000, "age across wrap = %u", (unsigned)spark_dash_age_ms());
    g_fake_us += (INT64_C(1) << 32) * 1000 + 1000000;
    CHECK(spark_dash_age_ms() == UINT32_MAX, "far future saturates stale");

    // ---- clear and demo
    spark_dash_clear();
    CHECK(!g_dash.valid && g_dash.state == DASH_NONE && spark_dash_age_ms() == UINT32_MAX &&
          g_dash.decode_x10 == SPARK_UNKNOWN && g_dash.model[0] == '\0', "clear");
    g_fake_us = 12345000;
    spark_dash_demo();
    CHECK(g_dash.valid && g_dash.state == DASH_OK && spark_dash_age_ms() == 0, "demo valid/age");
    CHECK(g_dash.decode_x10 == 421 && g_dash.prefill_x10 == 12345 && g_dash.slots_active == 1 &&
          g_dash.slots_total == 4 && g_dash.kv_pct == 35, "demo values");
    CHECK(strcmp(g_dash.model, "qwen3-coder-30b") == 0, "demo model = %s", g_dash.model);

    printf("%d/%d dash parser checks passed\n", total - failures, total);
    return failures != 0;
}

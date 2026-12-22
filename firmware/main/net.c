// net — Wi-Fi transport for SparkESP32.
//
// One task supervises the link and polls the agent:
//   * the link's state machine is link.c (UNCONFIGURED, BACKOFF, JOINING,
//     CONNECTED, SCANNING); this file feeds it Wi-Fi events and does the radio
//     work it asks for. Joins only ever start from the supervisor's tick, never
//     from the event handler, so a dead AP can't cause a reconnect storm
//   * once a second, GETs the agent's /stat (skipped while a USB sample is
//     fresh: USB always wins), feeds the shared parser, and classifies how the
//     poll went (status.c), so the screen can say why it's OFFLINE
// The Wi-Fi driver is told to keep its config in RAM only, so the passphrase
// lives in exactly one place: our NVS namespace (see SECURITY.md).

#include "net.h"
#include "display.h"
#include "settings.h"
#include "spark_data.h"
#include "spark_dash.h"
#include "ui.h"

#include <ctype.h>
#include <stdio.h>
#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "esp_event.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_wifi.h"
#include "nvs.h"

static const char *TAG = "net";

#define MAX_SSIDS        4
#define SSID_MAX         32
#define PASS_MAX         63
#define URL_MAX          127
#define HTTP_TIMEOUT_MS  2500

static SemaphoreHandle_t s_mtx;      // guards config, link, feed and poll diagnostics
static SemaphoreHandle_t s_radio;    // serializes driver calls across supervisor and console
static SemaphoreHandle_t s_stopped;  // default event loop has processed STA_STOP
static enum { RADIO_STOPPED, RADIO_READY, RADIO_USED, RADIO_STOPPING } s_radio_state;
static esp_netif_t *s_netif;

static char s_ssids[MAX_SSIDS][SSID_MAX + 1];
static char s_pass[PASS_MAX + 1];
static char s_url[URL_MAX + 1];
static link_t s_link;                // the link's state machine (and the SSID count)
static feed_t s_feed;                // how the last poll went
static char s_last_err[64];
static unsigned s_poll_ok, s_poll_err;

#define LOCK()   xSemaphoreTake(s_mtx, portMAX_DELAY)
#define UNLOCK() xSemaphoreGive(s_mtx)

// ESP-IDF events carry no attempt ID. Before reusing the radio, stop the
// previous station and wait for the default handlers to tear down DHCP and
// drain its queued events. A timeout leaves the stop pending for the next tick.
// Caller holds s_radio, never s_mtx (the event loop needs it).
static esp_err_t radio_ready(void)
{
    if (s_radio_state == RADIO_USED) {
        esp_err_t err = esp_wifi_stop();
        if (err != ESP_OK) return err;
        s_radio_state = RADIO_STOPPING;
    }
    if (s_radio_state == RADIO_STOPPING) {
        if (xSemaphoreTake(s_stopped, pdMS_TO_TICKS(2000)) != pdTRUE) return ESP_ERR_TIMEOUT;
        s_radio_state = RADIO_STOPPED;
    }
    if (s_radio_state == RADIO_STOPPED) {
        esp_err_t err = esp_wifi_start();
        if (err != ESP_OK) return err;
        esp_wifi_set_ps(WIFI_PS_NONE);          // avoid RX latency spikes
        s_radio_state = RADIO_READY;
    }
    return ESP_OK;
}

// ---------------------------------------------------------------- config

static int split_ssids(const char *csv, char out[MAX_SSIDS][SSID_MAX + 1])
{
    int n = 0;
    const char *p = csv;
    while (*p) {
        const char *comma = strchr(p, ',');
        size_t len = comma ? (size_t)(comma - p) : strlen(p);
        if (len == 0 || len > SSID_MAX || n == MAX_SSIDS) return -1;
        memcpy(out[n], p, len);
        out[n][len] = 0;
        n++;
        if (!comma) break;
        p = comma + 1;
        if (!*p) return -1;                    // trailing comma
    }
    return n;
}

// Publish the config and invalidate the old attempt in one critical section.
static void load_cfg(void)
{
    char csv[MAX_SSIDS * (SSID_MAX + 1) + 1];
    char tmp[MAX_SSIDS][SSID_MAX + 1] = {0};
    settings_get("ssids", csv, sizeof(csv), "");
    int n = csv[0] ? split_ssids(csv, tmp) : 0;
    LOCK();
    s_link.nssids = n > 0 ? n : 0;
    memcpy(s_ssids, tmp, sizeof(tmp));
    memset(s_pass, 0, sizeof(s_pass));           // don't leave an old passphrase's tail in RAM
    settings_get("pass", s_pass, sizeof(s_pass), "");
    settings_get("url", s_url, sizeof(s_url), "");
    link_reset(&s_link, spark_now_ms());
    s_feed = FEED_NONE;
    UNLOCK();
}

bool net_wifi_configured(void) { return net_link().nssids > 0; }

bool net_url_configured(void)
{
    if (!s_mtx) return false;
    LOCK();
    bool configured = s_url[0] != 0;
    UNLOCK();
    return configured;
}

link_t net_link(void)
{
    if (!s_mtx) return (link_t){0};            // before net_start(): unconfigured
    LOCK();
    link_t l = s_link;
    UNLOCK();
    return l;
}

bool net_wifi_is_connected(void) { return net_link().state == LINK_CONNECTED; }

feed_t net_feed(void)
{
    if (!s_mtx) return FEED_NONE;
    LOCK();
    feed_t feed = s_feed;
    UNLOCK();
    return feed;
}

// Build the driver config for the current SSID. Caller holds s_mtx.
static void build_config(wifi_config_t *wc)
{
    memset(wc, 0, sizeof(*wc));
    strlcpy((char *)wc->sta.ssid, s_ssids[s_link.cur], sizeof(wc->sta.ssid));
    strlcpy((char *)wc->sta.password, s_pass, sizeof(wc->sta.password));
    // threshold is a floor: a WPA2 floor still joins WPA3 / transition APs
    wc->sta.threshold.authmode = s_pass[0] ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN;
    wc->sta.sae_pwe_h2e = WPA3_SAE_PWE_BOTH;
    wc->sta.pmf_cfg.capable = true;
}

// Persist one setting, reload the RAM config, and (for link settings) rejoin.
static esp_err_t save(const char *key, const char *val, bool relink)
{
    xSemaphoreTake(s_radio, portMAX_DELAY);
    esp_err_t err = settings_set(key, val);
    if (err == ESP_OK && relink) {
        load_cfg();
        err = radio_ready();
    } else if (err == ESP_OK) {
        LOCK();
        strlcpy(s_url, val, sizeof(s_url));
        link_invalidate_polls(&s_link);
        s_feed = FEED_NONE;
        UNLOCK();
    }
    xSemaphoreGive(s_radio);
    return err;
}

esp_err_t net_set_ssids(const char *csv)
{
    char tmp[MAX_SSIDS][SSID_MAX + 1];
    if (split_ssids(csv, tmp) <= 0) return ESP_ERR_INVALID_ARG;
    return save("ssids", csv, true);
}

esp_err_t net_set_pass(const char *pass)
{
    size_t len = strlen(pass);
    if (len != 0 && (len < 8 || len > PASS_MAX)) return ESP_ERR_INVALID_ARG;   // WPA2/3 PSK rules
    return save("pass", pass, true);
}

esp_err_t net_set_url(const char *url)
{
    if (strncmp(url, "http://", 7) != 0 || strlen(url) > URL_MAX || !url[7])
        return ESP_ERR_INVALID_ARG;                // plain HTTP on the LAN only
    return save("url", url, false);
}

esp_err_t net_clear(void)
{
    xSemaphoreTake(s_radio, portMAX_DELAY);
    esp_err_t err = settings_set("ssids", NULL);
    if (err == ESP_OK) err = settings_set("pass", NULL);
    if (err == ESP_OK) err = settings_set("url", NULL);
    load_cfg();                                    // whatever NVS now holds
    esp_err_t reset = radio_ready();
    xSemaphoreGive(s_radio);
    return err == ESP_OK ? reset : err;
}

// ---------------------------------------------------------------- wifi events

static void wifi_event_handler(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_STOP) {
        xSemaphoreGive(s_stopped);
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        wifi_event_sta_disconnected_t *d = (wifi_event_sta_disconnected_t *)data;
        int reason = d ? d->reason : 0;
        LOCK();
        if (s_link.state == LINK_JOINING)
            snprintf(s_last_err, sizeof(s_last_err), "join '%s' reason %d", s_ssids[s_link.cur], reason);
        link_disconnected(&s_link, reason, spark_now_ms());
        UNLOCK();
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *e = (ip_event_got_ip_t *)data;
        esp_netif_ip_info_t current;
        if (!e || e->esp_netif != s_netif || !e->ip_info.ip.addr ||
            esp_netif_get_ip_info(s_netif, &current) != ESP_OK || current.ip.addr != e->ip_info.ip.addr)
            return;
        LOCK();
        if (link_joined(&s_link, spark_now_ms())) {
            s_feed = FEED_NONE;
            ESP_LOGI(TAG, "joined '%s', ip " IPSTR, s_ssids[s_link.cur], IP2STR(&e->ip_info.ip));
        } else if (s_link.state == LINK_CONNECTED && e->ip_changed) {
            link_invalidate_polls(&s_link);     // existing sockets used the previous address
        }
        UNLOCK();
    }
}

// Caller holds s_radio. Only enter JOINING after the old events have drained.
static void supervise_link(void)
{
    LOCK();
    if (s_link.state == LINK_JOINING) link_tick(&s_link, spark_now_ms());  // timeout
    bool idle = s_link.state == LINK_BACKOFF || s_link.state == LINK_UNCONFIGURED;
    UNLOCK();
    if (!idle) return;

    esp_err_t err = radio_ready();
    if (err != ESP_OK) {
        LOCK();
        snprintf(s_last_err, sizeof(s_last_err), "radio reset %s", esp_err_to_name(err));
        UNLOCK();
        return;
    }

    wifi_config_t wc;
    LOCK();
    int was = s_link.cur;
    bool join = link_tick(&s_link, spark_now_ms());
    if (join) {
        if (s_link.cur != was) ESP_LOGW(TAG, "trying next ssid '%s'", s_ssids[s_link.cur]);
        build_config(&wc);
    }
    UNLOCK();
    if (!join) return;

    err = esp_wifi_set_config(WIFI_IF_STA, &wc);
    if (err == ESP_OK) {
        s_radio_state = RADIO_USED;
        err = esp_wifi_connect();
    }
    memset(&wc, 0, sizeof(wc));                    // don't leave the passphrase on the stack
    if (err != ESP_OK) {
        LOCK();
        link_join_not_started(&s_link, spark_now_ms());
        snprintf(s_last_err, sizeof(s_last_err), "connect %s", esp_err_to_name(err));
        UNLOCK();
    }
}

// ---------------------------------------------------------------- poll

typedef struct {
    bool connected;      // the TCP connection was made
    int sock_errno;      // why not, if it wasn't
    int status;          // HTTP status, 0 if none came back
    char error[sizeof(s_last_err)];
} poll_info_t;

// Keep errors local too: the endpoint may have changed while HTTP blocked.
static int http_get(const char *url, char *buf, int cap, poll_info_t *pi)
{
    *pi = (poll_info_t){0};
    esp_http_client_config_t cfg = {
        .url = url,
        .timeout_ms = HTTP_TIMEOUT_MS,
        .buffer_size = 512,
        .disable_auto_redirect = true,
    };
    esp_http_client_handle_t c = esp_http_client_init(&cfg);
    if (!c) { strlcpy(pi->error, "http init", sizeof(pi->error)); return -1; }
    int n = -1;
    esp_err_t err = esp_http_client_open(c, 0);
    if (err == ESP_OK) {
        pi->connected = true;
        int64_t clen = esp_http_client_fetch_headers(c);
        int st = pi->status = esp_http_client_get_status_code(c);
        if (st != 200) {
            snprintf(pi->error, sizeof(pi->error), "http %d", st);   // 503 = agent stale
        } else if (clen <= 0 || clen >= cap) {
            snprintf(pi->error, sizeof(pi->error), "bad length %lld", (long long)clen);
        } else {
            int tot = esp_http_client_read_response(c, buf, (int)clen);
            if (tot < 0) tot = 0;
            buf[tot] = 0;
            if (tot == clen) n = tot;
            else snprintf(pi->error, sizeof(pi->error), "short body %d/%lld", tot, (long long)clen);
        }
    } else {
        pi->sock_errno = esp_http_client_get_errno(c);
        snprintf(pi->error, sizeof(pi->error), "connect %s (errno %d)", esp_err_to_name(err), pi->sock_errno);
    }
    esp_http_client_close(c);
    esp_http_client_cleanup(c);
    return n;
}

// Caller holds display_lock. UINT32_MAX means USB is not feeding.
static uint32_t usb_age_ms(void)
{
    return g_spark.source == SRC_USB ? spark_age_ms() : UINT32_MAX;
}

static int split_line(char *line, char **argv, int max)
{
    char *tok = NULL;
    int argc = 0;
    for (char *t = strtok_r(line, " \t\r\n", &tok); t && argc < max; t = strtok_r(NULL, " \t\r\n", &tok))
        argv[argc++] = t;
    return argc;
}

static void poll_once(void)
{
    static char body[768];                        // v2 stat line + optional v3 dash line
    char url[URL_MAX + 8];                         // + "?v=N"
    // Take display_lock before s_mtx, the same order as ui_status().
    if (display_lock(500) != ESP_OK) return;
    LOCK();
    uint32_t generation = s_link.generation;
    bool poll = s_url[0] && link_poll_current(&s_link, generation, usb_age_ms());
    strlcpy(url, s_url, sizeof(url));
    UNLOCK();
    display_unlock();
    if (!poll) return;
    // Ask for the newest protocol the parser reads. Agents from before v2 ignore the query
    // and answer v1, which the parser still takes (docs/protocol.md). Agents with v3 may
    // append a second `dash` line; older agents answer only the stat line.
    size_t n = strlen(url);
    snprintf(url + n, sizeof(url) - n, "%cv=%d", strchr(url, '?') ? '&' : '?', SPARK_PROTO);

    poll_info_t pi;
    char *argv[12];             // a v2 line is 11 tokens; one more catches a longer one
    char *dargv[12];            // a v3 dash line is 10 tokens
    int argc = 0, dargc = 0;
    bool have_dash = false;
    int len = http_get(url, body, sizeof(body), &pi);
    if (len > 0) {
        // First line is the stat sample; an optional second line is the sparkDash line.
        char *nl = strchr(body, '\n');
        if (nl) {
            *nl = '\0';
            char *line2 = nl + 1;
            char *nl2 = strchr(line2, '\n');
            if (nl2) *nl2 = '\0';
            dargc = split_line(line2, dargv, 12);
            have_dash = dargc > 0;
        }
        argc = split_line(body, argv, 12);
    }

    // Validate and commit as one operation with respect to both USB and
    // reconfiguration. An obsolete response must not affect diagnostics either.
    if (display_lock(1000) != ESP_OK) return;
    LOCK();
    if (!link_poll_current(&s_link, generation, usb_age_ms())) {
        UNLOCK();
        display_unlock();
        return;
    }
    bool parsed = false;
    if (len > 0) {
        const char *why = "too many fields: update the agent";
        parsed = argc < 12 && spark_apply_args(argc, argv, SRC_WIFI, &why) == 0;
        if (!parsed) snprintf(pi.error, sizeof(pi.error), "bad stat line (%s)", why);
        if (parsed) {
            // The dash line is optional and never affects stat/feed classification.
            // An absent or malformed dash line clears the strip instead of leaving stale data.
            const char *dwhy = NULL;
            if (!(have_dash && dargc < 12 && spark_dash_apply_args(dargc, dargv, &dwhy) == 0))
                spark_dash_clear();
        }
    }
    s_feed = feed_classify(pi.connected, pi.sock_errno, pi.status, parsed);
    if (parsed) s_poll_ok++;
    else {
        s_poll_err++;
        strlcpy(s_last_err, pi.error, sizeof(s_last_err));
    }
    UNLOCK();                                  // ui_update reads the link
    if (parsed) ui_update();
    display_unlock();
}

static void net_task(void *arg)
{
    while (1) {
        xSemaphoreTake(s_radio, portMAX_DELAY);
        supervise_link();
        xSemaphoreGive(s_radio);
        poll_once();
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
}

// ---------------------------------------------------------------- start

static void purge_driver_copy(void)
{
    // Older firmware let the Wi-Fi driver persist SSID + passphrase in its own
    // NVS namespace. We use RAM storage now; wipe any copy left behind.
    nvs_handle_t h;
    if (nvs_open("nvs.net80211", NVS_READWRITE, &h) == ESP_OK) {
        nvs_erase_all(h);
        nvs_commit(h);
        nvs_close(h);
    }
}

void net_start(void)
{
    s_mtx = xSemaphoreCreateMutex();
    s_radio = xSemaphoreCreateMutex();
    s_stopped = xSemaphoreCreateBinary();
    ESP_ERROR_CHECK(s_mtx && s_radio && s_stopped ? ESP_OK : ESP_ERR_NO_MEM);
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    s_netif = esp_netif_create_default_wifi_sta();
    esp_netif_set_hostname(s_netif, "sparkesp32");

    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));
    purge_driver_copy();
    ESP_ERROR_CHECK(esp_event_handler_instance_register(WIFI_EVENT, WIFI_EVENT_STA_STOP,
                                                        wifi_event_handler, NULL, NULL));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(WIFI_EVENT, WIFI_EVENT_STA_DISCONNECTED,
                                                        wifi_event_handler, NULL, NULL));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(IP_EVENT, IP_EVENT_STA_GOT_IP,
                                                        wifi_event_handler, NULL, NULL));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    load_cfg();
    ESP_ERROR_CHECK(radio_ready());             // started even unconfigured so `wifi scan` works
    ESP_LOGI(TAG, "wifi up: %d ssid(s), url %s", s_link.nssids, s_url[0] ? s_url : "(unset)");

    xTaskCreatePinnedToCore(net_task, "net", 8192, NULL, 4, NULL, 0);
}

// ---------------------------------------------------------------- console helpers

void net_show(void)
{
    char ip[16] = "-";
    int rssi = 0;
    if (net_wifi_is_connected()) {
        esp_netif_ip_info_t info;
        if (esp_netif_get_ip_info(s_netif, &info) == ESP_OK)
            snprintf(ip, sizeof(ip), IPSTR, IP2STR(&info.ip));
        wifi_ap_record_t ap;
        if (esp_wifi_sta_get_ap_info(&ap) == ESP_OK) rssi = ap.rssi;
    }
    uint32_t now = spark_now_ms();
    LOCK();
    const link_t *l = &s_link;
    printf("NET-BEGIN\n");
    printf("configured=%d connected=%d cur='%s' ip=%s rssi=%d\n", l->nssids > 0,
           l->state == LINK_CONNECTED, l->nssids ? s_ssids[l->cur] : "", ip, rssi);
    printf("ssids=");
    for (int i = 0; i < l->nssids; i++) printf("%s%s", i ? "," : "", s_ssids[i]);
    printf(" pass=%s url=%s\n", s_pass[0] ? "set" : "unset", s_url[0] ? s_url : "unset");
    printf("link state=%s for_ms=%lu fails=%d reason=%d retry_in_ms=%ld feed=%s\n",
           link_state_name(l->state), (unsigned long)(now - l->since_ms), l->fails, l->reason,
           l->state == LINK_BACKOFF ? (long)(int32_t)(l->next_try_ms - now) : -1L, feed_name(s_feed));
    printf("poll ok=%u err=%u last_err='%s'\n", s_poll_ok, s_poll_err, s_last_err);
    printf("NET-END\n");
    UNLOCK();
}

static const char *auth_name(wifi_auth_mode_t m)
{
    switch (m) {
    case WIFI_AUTH_OPEN:          return "open";
    case WIFI_AUTH_WEP:           return "wep";
    case WIFI_AUTH_WPA_PSK:       return "wpa";
    case WIFI_AUTH_WPA2_PSK:      return "wpa2";
    case WIFI_AUTH_WPA_WPA2_PSK:  return "wpa/wpa2";
    case WIFI_AUTH_WPA3_PSK:      return "wpa3";
    case WIFI_AUTH_WPA2_WPA3_PSK: return "wpa2/wpa3";
    default:                      return "other";
    }
}

esp_err_t net_scan_print(void)
{
    xSemaphoreTake(s_radio, portMAX_DELAY);
    LOCK();
    link_scan(&s_link, spark_now_ms());            // the supervisor keeps off the radio
    s_feed = FEED_NONE;
    UNLOCK();
    esp_err_t err = radio_ready();
    wifi_scan_config_t sc = { .show_hidden = true };
    if (err == ESP_OK) err = esp_wifi_scan_start(&sc, true);
    if (err == ESP_OK) {
        uint16_t n = 24;
        static wifi_ap_record_t recs[24];
        esp_wifi_scan_get_ap_records(&n, recs);
        printf("SCAN-BEGIN %d\n", n);
        for (int i = 0; i < n; i++) {
            char ssid[33];
            strlcpy(ssid, (const char *)recs[i].ssid, sizeof(ssid));
            for (char *c = ssid; *c; c++)          // printable only: no ANSI/marker injection
                if (!isprint((unsigned char)*c) || *c == '\'') *c = '?';
            printf("ap ssid='%s' chan=%d rssi=%d auth=%s\n", ssid, recs[i].primary,
                   recs[i].rssi, auth_name(recs[i].authmode));
        }
        printf("SCAN-END\n");
    } else {
        printf("ERR scan %s\nSCAN-END\n", esp_err_to_name(err));
    }
    LOCK();
    link_reset(&s_link, spark_now_ms());
    UNLOCK();
    xSemaphoreGive(s_radio);
    return err;
}

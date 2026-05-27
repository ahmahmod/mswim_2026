/* ========================= mac_l2_stats.c (NEW VERSION) =========================
 * This version prints:
 * - L2 deltas (rx/tx counters)
 * - Duty-cycle counters from the driver (NETOPT_DC_WAKE_TIME / NETOPT_DC_TOTAL_TIME)
 * - Optional radio metrics (channel, txpower, cca_th, last_ed, rssi, cca_clear, state, retries_needed)
 *
 * No strict-aliasing / cast-align issues.
 */
#include <stdio.h>
#include <string.h>
#include <errno.h>
#include <inttypes.h>

#include "kernel_defines.h"
#include "thread.h"

#if IS_USED(MODULE_ZTIMER_MSEC)
#include "ztimer.h"
#else
#include "xtimer.h"
#endif

#include "net/netif.h"
#include "net/netopt.h"
#include "net/netstats.h"
#include "net/gnrc/netif.h"

#include "net/gnrc/gomach/gomach.h"
// #include "include/net/gnrc/gomach/gomach_internal.h"

/* ---- configuration ---- */
#ifndef MAC_L2_STATS_STACKSIZE
#define MAC_L2_STATS_STACKSIZE   (THREAD_STACKSIZE_DEFAULT + 2048)
#endif

#ifndef MAC_L2_STATS_PRIO
#define MAC_L2_STATS_PRIO        (THREAD_PRIORITY_MAIN - 1)
#endif

/* ---- thread state ---- */
static char _stack[MAC_L2_STATS_STACKSIZE];
static kernel_pid_t _pid = KERNEL_PID_UNDEF;

static uint32_t _period_ms = 5000;

/* Keep previous counters per interface (simple fixed cache).
 * If you have many interfaces, increase this.
 */
#ifndef MAC_L2_STATS_MAX_IFACES
#define MAC_L2_STATS_MAX_IFACES  (8)
#endif

typedef struct {
    netif_t *iface;
    netstats_t prev;
    int initialized;
} _iface_cache_t;

static _iface_cache_t _cache[MAC_L2_STATS_MAX_IFACES];

// static uint32_t _u32_diff(uint32_t cur, uint32_t prev)
// {
//     return (uint32_t)(cur - prev); /* wrap-safe */
// }

static uint16_t _burstiness_x1000(uint32_t n, uint64_t sum, uint64_t sq_sum)
{
    if ((n == 0U) || (sq_sum == 0U)) {
        return 0U;
    }

    uint64_t denom = ((uint64_t)n * sq_sum);
    uint64_t numer = 0U;

    if (denom > (sum * sum)) {
        numer = denom - (sum * sum);
    }

    uint64_t scaled = (numer * 1000ULL + (denom / 2ULL)) / denom;
    if (scaled > 1000ULL) {
        scaled = 1000ULL;
    }

    return (uint16_t)scaled;
}

uint32_t gnrc_mac_metrics_now_ms(void)
{
#if IS_USED(MODULE_ZTIMER_MSEC)
    return (uint32_t)ztimer_now(ZTIMER_MSEC);
#else
    return (uint32_t)((xtimer_now_usec64() / US_PER_MS) & UINT32_MAX);
#endif
}

static _iface_cache_t *_get_cache_entry(netif_t *iface)
{
    for (unsigned i = 0; i < MAC_L2_STATS_MAX_IFACES; i++) {
        if (_cache[i].iface == iface) {
            return &_cache[i];
        }
    }
    for (unsigned i = 0; i < MAC_L2_STATS_MAX_IFACES; i++) {
        if (_cache[i].iface == NULL) {
            _cache[i].iface = iface;
            _cache[i].initialized = 0;
            memset(&_cache[i].prev, 0, sizeof(_cache[i].prev));
            return &_cache[i];
        }
    }
    return NULL;
}

static int _get_l2_stats(netif_t *iface, netstats_t *out)
{
    netstats_t *p = NULL;

    /* GNRC netif expects NETOPT_STATS to return a POINTER to netstats_t */
    int res = netif_get_opt(iface, NETOPT_STATS, NETSTATS_LAYER2, &p, sizeof(p));
    if (res < 0) return res;
    if (p == NULL) return -ENODATA;

    *out = *p;
    return (int)sizeof(*out);
}

static void _print_iface_name(netif_t *iface)
{
    char name[CONFIG_NETIF_NAMELENMAX];
    netif_get_name(iface, name);
    printf("%s", name);
}

/* ---------- Safe netopt getters (no aliasing / no alignment tricks) ---------- */
static int _get_opt_u64(netif_t *iface, netopt_t opt, uint64_t *out)
{
    uint64_t v = 0;
    int res = netif_get_opt(iface, opt, NETSTATS_LAYER2, &v, sizeof(v));
    if (res < 0) return res;
    if (res != (int)sizeof(uint64_t)) return -ENOTSUP;
    *out = v;
    return 0;
}

static int _get_opt_u16_strict(netif_t *iface, netopt_t opt, uint16_t *out)
{
    uint16_t v = 0;
    int res = netif_get_opt(iface, opt, NETSTATS_LAYER2, &v, sizeof(v));
    if (res < 0) {
        return res;
    }
    *out = v;
    return 0;
}


static int _get_opt_i16(netif_t *iface, netopt_t opt, int16_t *out)
{
    int16_t v16 = 0;
    int res = netif_get_opt(iface, opt, NETSTATS_LAYER2, &v16, sizeof(v16));
    if (res < 0){
        // printf("Error getting opt %d: %d\n", opt, res);
        return res;
    }

    if (res == (int)sizeof(int16_t)) {
        *out = v16;
        return 0;
    }
    if (res == (int)sizeof(int)) {
        int vi = 0;
        res = netif_get_opt(iface, opt, NETSTATS_LAYER2, &vi, sizeof(vi));
        if (res < 0) return res;
        *out = (int16_t)vi;
        return 0;
    }
    if (res == (int)sizeof(int8_t)) {
        int8_t v8 = 0;
        res = netif_get_opt(iface, opt, NETSTATS_LAYER2, &v8, sizeof(v8));
        if (res < 0) return res;
        *out = (int16_t)v8;
        return 0;
    }

    *out = v16;
    return 0;
}

static int _get_opt_i8(netif_t *iface, netopt_t opt, int8_t *out)
{
    int8_t v = 0;
    int res = netif_get_opt(iface, opt, NETSTATS_LAYER2, &v, sizeof(v));
    if (res < 0) return res;
    *out = v;
    return 0;
}

// static int _get_opt_u8(netif_t *iface, netopt_t opt, uint8_t *out)
// {
//     uint8_t v = 0;
//     int res = netif_get_opt(iface, opt, NETSTATS_LAYER2, &v, sizeof(v));
//     if (res < 0) 
//     {
//         // printf("Error getting opt %d: %d\n", opt, res);
//         return res;
//     }
//     *out = v;
//     return 0;
// }

// static int _get_opt_u32(netif_t *iface, netopt_t opt, uint32_t *out)
// {
//     uint32_t v = 0;
//     int res = netif_get_opt(iface, opt, NETSTATS_LAYER2, &v, sizeof(v));
//     if (res < 0) return res;
//     if (res != (int)sizeof(uint32_t)) return -ENOTSUP;
//     *out = v;
//     return 0;
// }

static int _get_opt_enable(netif_t *iface, netopt_t opt, uint8_t *out_01)
{
    netopt_enable_t v = NETOPT_DISABLE;
    int res = netif_get_opt(iface, opt, NETSTATS_LAYER2, &v, sizeof(v));
    if (res < 0) return res;
    *out_01 = (v == NETOPT_ENABLE) ? 1U : 0U;
    return 0;
}

static int _get_state(netif_t *iface, uint8_t *out_state)
{
    netopt_state_t st = NETOPT_STATE_OFF;
    int res = netif_get_opt(iface, NETOPT_STATE, NETSTATS_LAYER2, &st, sizeof(st));
    if (res < 0) return res;
    *out_state = (uint8_t)st;
    return 0;
}
/* --------------------------------------------------------------------------- */

static void _print_header_once(void)
{
    // puts("[MAC]: columns="
    //      "iface,t_ms,"
    //      "wake_ms,total_ms,"
    //      "chan,txp_dbm,cca_th_dbm,ed_dbm,rssi_dbm,cca_clear,state,"
    //     //  "tx_retries_needed,"
    //     //  "tx_busy_cnt,tx_fail_cnt,tx_noack_cnt,tx_success_cnt,"
    //     //  "abs_rx_pkts,abs_rx_bytes,abs_tx_uc,abs_tx_mc,abs_tx_bytes,"
    //     "tx_success,tx_fail,tx_busy"
    //     ",tx_queue_drop"
    //      );

    puts("[MAC]: columns="
     "iface,t_ms,"
     "wake_ms,total_ms,"
     "chan,txp_dbm,cca_th_dbm,ed_dbm,rssi_dbm,cca_clear,state,"
     "tx_success,tx_fail,tx_busy,tx_queue_drop,"
     "burstiness");

}

// static uint32_t _gomach_dump_tx_queues(gnrc_netif_t *netif)
// {
//     int total = 0;

//     for (unsigned i = 0; i < CONFIG_GNRC_MAC_NEIGHBOR_COUNT; i++) {
//         int q = gnrc_priority_pktqueue_length(&netif->mac.tx.neighbors[i].queue);
//         total += q;
//     }
//     return total;

//     //     if (q > 0) {
//     //         if (i == 0) {
//     //             printf("[GoMacH] TXQ bcast: %d\n", q);
//     //         }
//     //         else {
//     //             printf("[GoMacH] TXQ n=%u: %d\n", i, q);
//     //         }
//     //     }
//     // }

//     // printf("[GoMacH] TXQ total=%d\n", total);
// }


static void *_mac_l2_stats_thread(void *arg)
{
    (void)arg;

    _print_header_once();

    while (1) {
        uint32_t now = gnrc_mac_metrics_now_ms();
        netif_t *iface = NULL;

        while ((iface = netif_iter(iface))) {
            netstats_t cur;
            int res = _get_l2_stats(iface, &cur);
            if (res < 0) {
                continue;
            }

            _iface_cache_t *ce = _get_cache_entry(iface);
            if (!ce) {
                continue;
            }

            if (!ce->initialized) {
                ce->prev = cur;
                ce->initialized = 1;
                continue; /* skip first delta */
            }

            /* deltas for this period */
            // uint32_t d_rx_pkts  = _u32_diff(cur.rx_count, ce->prev.rx_count);
            // uint32_t d_rx_bytes = _u32_diff(cur.rx_bytes, ce->prev.rx_bytes);
            // uint32_t d_tx_uc    = _u32_diff(cur.tx_unicast_count, ce->prev.tx_unicast_count);
            // uint32_t d_tx_mc    = _u32_diff(cur.tx_mcast_count, ce->prev.tx_mcast_count);
            // uint32_t d_tx_bytes = _u32_diff(cur.tx_bytes, ce->prev.tx_bytes);
            // uint32_t d_tx_ok    = _u32_diff(cur.tx_success, ce->prev.tx_success);
            // uint32_t d_tx_fail  = _u32_diff(cur.tx_failed, ce->prev.tx_failed);

            /* duty-cycle (exact, from driver) -> ms */
            uint64_t wake_us = 0, total_us = 0;
            uint32_t wake_ms = 0, total_ms = 0;

            if (_get_opt_u64(iface, NETOPT_DC_WAKE_TIME, &wake_us) == 0 &&
                _get_opt_u64(iface, NETOPT_DC_TOTAL_TIME, &total_us) == 0) {
                wake_ms  = (uint32_t)(wake_us  / 1000ULL);
                total_ms = (uint32_t)(total_us / 1000ULL);
            }

            /* optional radio metrics (best-effort) */
            uint16_t chan = 0xFFFF;
            int16_t  txp  = (int16_t)0x7FFF;
            int8_t   cca_th = (int8_t)0x7F;
            int8_t   ed   = (int8_t)0x7F;
            int16_t  rssi = (int16_t)0x7FFF;
            uint8_t  cca_clear = 0xFF;
            uint8_t  st = 0xFF;
            // uint8_t  tx_retries_needed = 0xFF;

            /* driver-specific tx failure/busy counters (best-effort) */
            // uint32_t tx_busy_cnt = 0;
            // uint32_t tx_fail_cnt = 0;
            // uint32_t tx_noack_cnt = 0;
            // uint32_t tx_success_cnt = 0;

            // (void)_get_opt_u32(iface, NETOPT_AT86RF2XX_TX_BUSY_CNT, &tx_busy_cnt);
            // (void)_get_opt_u32(iface, NETOPT_AT86RF2XX_TX_FAIL_CNT, &tx_fail_cnt);
            // (void)_get_opt_u32(iface, NETOPT_AT86RF2XX_TX_NOACK_CNT, &tx_noack_cnt);
            // (void)_get_opt_u32(iface, NETOPT_AT86RF2XX_TX_SUCCESS_CNT, &tx_success_cnt);

            (void)_get_opt_u16_strict(iface, NETOPT_CHANNEL, &chan);
            (void)_get_opt_i16(iface, NETOPT_TX_POWER, &txp);
            (void)_get_opt_i8(iface, NETOPT_CCA_THRESHOLD, &cca_th);
            (void)_get_opt_i8(iface, NETOPT_LAST_ED_LEVEL, &ed);
            (void)_get_opt_i16(iface, NETOPT_RSSI, &rssi);
            (void)_get_opt_enable(iface, NETOPT_IS_CHANNEL_CLR, &cca_clear);
            (void)_get_state(iface, &st);
            // (void)_get_opt_u8(iface, NETOPT_TX_RETRIES_NEEDED, &tx_retries_needed);

            // uint32_t total_queue_size = 0;
            // total_queue_size = _gomach_dump_tx_queues(gnrc_netif_get_by_pid(netif_get_id(iface)));

            /* One-line log */
            /* One-line log (decomposed to reduce printf stack usage) */

            gomach_burst_snapshot_t bs = {0};
            uint16_t burstiness_x1000 = 0;

            gnrc_netif_t *gnetif = gnrc_netif_get_by_pid(netif_get_id(iface));
            if (gnetif) {
                if (gnrc_gomach_burstiness_snapshot_reset(gnetif, &bs) == 0) {
                    burstiness_x1000 = _burstiness_x1000(bs.iat_count, bs.iat_sum_ms, bs.iat_sq_sum_ms);
                }
            }

            printf("MAC_METRICS,");
            _print_iface_name(iface);

            printf(",%" PRIu32, now);

            /* deltas (currently commented in your format) */
            /*
            printf(",%" PRIu32 ",%" PRIu32, d_rx_pkts, d_rx_bytes);
            printf(",%" PRIu32 ",%" PRIu32 ",%" PRIu32, d_tx_uc, d_tx_mc, d_tx_bytes);
            printf(",%" PRIu32 ",%" PRIu32, d_tx_ok, d_tx_fail);
            */

            printf(",%" PRIu32 ",%" PRIu32, wake_ms, total_ms);

            printf(",%u", (unsigned)chan);
            printf(",%d", (int)txp);
            printf(",%d", (int)cca_th);
            printf(",%d", (int)ed);
            printf(",%d", (int)rssi);
            printf(",%u", (unsigned)cca_clear);
            printf(",%u", (unsigned)st);
            // printf(",%u", (unsigned)tx_retries_needed);
            // printf(",%" PRIu32 ",%" PRIu32 ",%" PRIu32 ",%" PRIu32, tx_busy_cnt, tx_fail_cnt, tx_noack_cnt, tx_success_cnt);

            // printf(",%" PRIu32, cur.rx_count);
            // printf(",%" PRIu32, cur.rx_bytes);
            // printf(",%" PRIu32, cur.tx_unicast_count);
            // printf(",%" PRIu32, cur.tx_mcast_count);
            // printf(",%" PRIu32, cur.tx_bytes);
            printf(",%" PRIu32, cur.tx_success); // pkt sent successfully
            printf(",%" PRIu32, cur.tx_failed); // pkt failed to send (no ack received)
            printf(",%" PRIu32, cur.tx_busy); // channel busy on send attempts
            /* total failure = tx_failed + tx_busy */
            printf(",%" PRIu32, cur.tx_queue_drop); // packets dropped due to tx queue full
            
            printf(",%u.%03u",
                    (unsigned)(burstiness_x1000 / 1000U),
                    (unsigned)(burstiness_x1000 % 1000U));
            printf("\n");

            ce->prev = cur;

        }

#if IS_USED(MODULE_ZTIMER_MSEC)
        ztimer_sleep(ZTIMER_MSEC, _period_ms);
#else
        xtimer_usleep((uint64_t)_period_ms * 1000ULL);
#endif
    }

    return NULL;
}

void mac_l2_stats_init(uint32_t period_ms)
{
    _period_ms = (period_ms == 0) ? 1000 : period_ms;

    if (_pid != KERNEL_PID_UNDEF) {
        return; /* already running */
    }

    memset(_cache, 0, sizeof(_cache));

    _pid = thread_create(_stack, sizeof(_stack),
                         MAC_L2_STATS_PRIO, THREAD_CREATE_STACKTEST,
                         _mac_l2_stats_thread, NULL, "mac_l2_stats");
}

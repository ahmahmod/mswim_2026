#include <stdio.h>
#include <string.h>
#include <errno.h>

#include "thread.h"
#include "kernel_defines.h"

#if IS_USED(MODULE_ZTIMER_MSEC)
#include "ztimer.h"
#else
#include "xtimer.h"
#endif

#include "net/netif.h"
#include "net/netopt.h"
#include "net/netstats.h"

/* 6Lo fragmentation stats */
#include "net/gnrc/sixlowpan/frag/stats.h"
#ifdef MODULE_GNRC_SIXLOWPAN_FRAG_SFR_STATS
#include "net/gnrc/sixlowpan/frag/sfr.h"
#endif

#ifndef IPV6_STATS_STACKSIZE
#define IPV6_STATS_STACKSIZE   (THREAD_STACKSIZE_DEFAULT)
#endif

#ifndef IPV6_STATS_PRIO
#define IPV6_STATS_PRIO        (THREAD_PRIORITY_MAIN - 1)
#endif

#ifndef IPV6_STATS_MAX_IFACES
#define IPV6_STATS_MAX_IFACES  (8)
#endif

#define PRINT_6LOW_FRAG_STATS (1)

static char _stack[IPV6_STATS_STACKSIZE];
static kernel_pid_t _pid = KERNEL_PID_UNDEF;
static uint32_t _period_ms = 5000;

typedef struct {
    netif_t *iface;
    netstats_t prev;
    int initialized;
} _iface_cache_t;


static _iface_cache_t _cache[IPV6_STATS_MAX_IFACES];

#if PRINT_6LOW_FRAG_STATS
static int _frag_cols_printed = 0;
#endif


static uint32_t _now_ms(void)
{
#if IS_USED(MODULE_ZTIMER_MSEC)
    return (uint32_t)ztimer_now(ZTIMER_MSEC);
#else
    return (uint32_t)(xtimer_now_usec64() / 1000ULL);
#endif
}

static uint32_t _u32_diff(uint32_t cur, uint32_t prev)
{
    return (uint32_t)(cur - prev); /* wrap-safe */
}

static _iface_cache_t *_get_cache_entry(netif_t *iface)
{
    for (unsigned i = 0; i < IPV6_STATS_MAX_IFACES; i++) {
        if (_cache[i].iface == iface) {
            return &_cache[i];
        }
    }
    for (unsigned i = 0; i < IPV6_STATS_MAX_IFACES; i++) {
        if (_cache[i].iface == NULL) {
            _cache[i].iface = iface;
            _cache[i].initialized = 0;
            memset(&_cache[i].prev, 0, sizeof(_cache[i].prev));
            return &_cache[i];
        }
    }
    return NULL;
}

static int _get_ipv6_stats(netif_t *iface, netstats_t *out)
{
    netstats_t *p = NULL;

    int res = netif_get_opt(iface, NETOPT_STATS, NETSTATS_IPV6,
                            &p, sizeof(p));   /* NOTE: sizeof(pointer) */
    if (res < 0 || p == NULL) {
        return -ENOTSUP;
    }

    *out = *p;  /* snapshot copy */
    return 0;
}

static void _print_iface_name(netif_t *iface)
{
    char name[CONFIG_NETIF_NAMELENMAX];
    netif_get_name(iface, name);
    printf("%s", name);
}

#if PRINT_6LOW_FRAG_STATS
static void _print_6lo_frag_stats(void)
{
    gnrc_sixlowpan_frag_stats_t *s = gnrc_sixlowpan_frag_stats_get();
    uint32_t now = _now_ms();   /* uses the helper I gave you earlier */

    if (!_frag_cols_printed) {
        printf("[6LO_FRAG]: columns="
               "t_ms,rbuf_full,frag_full"
#ifdef MODULE_GNRC_SIXLOWPAN_FRAG_VRB
               ",vrb_full"
#endif
               ",frags_complete,dgs_complete"
#ifdef MODULE_GNRC_SIXLOWPAN_FRAG_SFR_STATS
               ",dg_resends,frags_sent_u,frags_sent_a,frags_sent_fwd,"
               "frag_resend_nack,frag_resend_to,"
               "ack_full,ack_part,ack_abort,ack_fwd"
#endif
               "\n");
        _frag_cols_printed = 1;
    }

    printf("6LO_FRAG_METRICS,%" PRIu32 ",%u,%u",
           now,
           (unsigned)s->rbuf_full,
           (unsigned)s->frag_full);

#ifdef MODULE_GNRC_SIXLOWPAN_FRAG_VRB
    printf(",%u", (unsigned)s->vrb_full);
#endif

    printf(",%u,%u",
           (unsigned)s->fragments,
           (unsigned)s->datagrams);

#ifdef MODULE_GNRC_SIXLOWPAN_FRAG_SFR_STATS
    gnrc_sixlowpan_frag_sfr_stats_t sfr;
    gnrc_sixlowpan_frag_sfr_stats_get(&sfr);

    printf(",%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu",
           (unsigned long)sfr.datagram_resends,
           (unsigned long)sfr.fragments_sent.usual,
           (unsigned long)sfr.fragments_sent.aborts,
           (unsigned long)sfr.fragments_sent.forwarded,
           (unsigned long)sfr.fragment_resends.by_nack,
           (unsigned long)sfr.fragment_resends.by_timeout,
           (unsigned long)sfr.acks.full,
           (unsigned long)sfr.acks.partly,
           (unsigned long)sfr.acks.aborts,
           (unsigned long)sfr.acks.forwarded);
#endif

    printf("\n");
}
#endif /* PRINT_6LOW_FRAG_STATS */

static void *_ipv6_stats_thread(void *arg)
{
    (void)arg;

    

    while (1) {
        netif_t *iface = NULL;
        uint32_t now = _now_ms();

        while ((iface = netif_iter(iface))) {
            netstats_t cur;
            int res = _get_ipv6_stats(iface, &cur);
            if (res < 0) {
                continue;
            }

            _iface_cache_t *ce = _get_cache_entry(iface);
            if (!ce) {
                /* No cache slot: print ABS only, deltas = 0 */
                uint32_t cur_tx_pkts = cur.tx_unicast_count + cur.tx_mcast_count;

                printf("IPV6_METRICS,");
                _print_iface_name(iface);
                printf(",%" PRIu32 ",%" PRIu32
                       ",0,0,0,0,0,0,0"
                       ",%" PRIu32 ",%" PRIu32 ",%" PRIu32 ",%" PRIu32 ",%" PRIu32 ",%" PRIu32 ",%" PRIu32 "\n",
                       now, _period_ms,
                       cur.rx_count, cur.rx_bytes,
                       cur_tx_pkts, cur.tx_mcast_count, cur.tx_bytes,
                       cur.tx_success, cur.tx_failed);
                continue;
            }

            if (!ce->initialized) {
                ce->prev = cur;
                ce->initialized = 1;
                continue;
            }

            uint32_t d_rx_pkts  = _u32_diff(cur.rx_count, ce->prev.rx_count);
            uint32_t d_rx_bytes = _u32_diff(cur.rx_bytes, ce->prev.rx_bytes);

            uint32_t cur_tx_pkts  = cur.tx_unicast_count + cur.tx_mcast_count;
            uint32_t prev_tx_pkts = ce->prev.tx_unicast_count + ce->prev.tx_mcast_count;
            uint32_t d_tx_pkts  = _u32_diff(cur_tx_pkts, prev_tx_pkts);

            uint32_t d_tx_mcast = _u32_diff(cur.tx_mcast_count, ce->prev.tx_mcast_count);
            uint32_t d_tx_bytes = _u32_diff(cur.tx_bytes, ce->prev.tx_bytes);
            uint32_t d_tx_ok    = _u32_diff(cur.tx_success, ce->prev.tx_success);
            uint32_t d_tx_fail  = _u32_diff(cur.tx_failed, ce->prev.tx_failed);

            /* One-line log (easy to parse) */
            printf("IPV6_METRICS,");
            _print_iface_name(iface);
            printf(",%" PRIu32 ",%" PRIu32
                   ",%" PRIu32 ",%" PRIu32 ",%" PRIu32 ",%" PRIu32 ",%" PRIu32 ",%" PRIu32 ",%" PRIu32
                   ",%" PRIu32 ",%" PRIu32 ",%" PRIu32 ",%" PRIu32 ",%" PRIu32 ",%" PRIu32 ",%" PRIu32 "\n",
                   now, _period_ms,
                   d_rx_pkts, d_rx_bytes,
                   d_tx_pkts, d_tx_mcast, d_tx_bytes,
                   d_tx_ok, d_tx_fail,
                   cur.rx_count, cur.rx_bytes,
                   cur_tx_pkts, cur.tx_mcast_count, cur.tx_bytes,
                   cur.tx_success, cur.tx_failed);

            ce->prev = cur;
        }

    #if PRINT_6LOW_FRAG_STATS
        /* keep your 6Lo frag stats print if you want (also can be CSV-ized) */
        _print_6lo_frag_stats();
    #endif

#if IS_USED(MODULE_ZTIMER_MSEC)
        ztimer_sleep(ZTIMER_MSEC, _period_ms);
#else
        xtimer_usleep((uint64_t)_period_ms * 1000ULL);
#endif
    }

    return NULL;
}

void ipv6_stats_init(uint32_t period_ms)
{
    _period_ms = (period_ms == 0) ? 1000 : period_ms;

    if (_pid != KERNEL_PID_UNDEF) {
        return; /* already running */
    }

    memset(_cache, 0, sizeof(_cache));

    _pid = thread_create(_stack, sizeof(_stack),
                        IPV6_STATS_PRIO, THREAD_CREATE_STACKTEST,
                        _ipv6_stats_thread, NULL, "ipv6_stats");

    /* Print columns once */
    printf("[IPV6]: columns="
           "iface,t_ms,dt_ms,"
           "d_rx_pkts,d_rx_bytes,d_tx_pkts,d_tx_mcast,d_tx_bytes,d_tx_ok,d_tx_fail,"
           "rx_pkts,rx_bytes,tx_pkts,tx_mcast,tx_bytes,tx_ok,tx_fail\n");
}

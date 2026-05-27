/*
 * Copyright (C) 2015-17 Freie Universität Berlin
 *
 * This file is subject to the terms and conditions of the GNU Lesser
 * General Public License v2.1. See the file LICENSE in the top level
 * directory for more details.
 */

/**
 * @ingroup     examples
 * @{
 *
 * @file
 * @brief       Demonstrating the sending and receiving of UDP data
 *
 * @author      Hauke Petersen <hauke.petersen@fu-berlin.de>
 * @author      Martine Lenders <m.lenders@fu-berlin.de>
 *
 * @}
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdbool.h>
#include <inttypes.h>
#include <errno.h>

#include "irq.h"
#include "thread.h"

#include "net/gnrc.h"
#include "net/gnrc/ipv6.h"
#include "net/gnrc/netif.h"
#include "net/gnrc/netif/hdr.h"
#include "net/gnrc/udp.h"
#include "net/gnrc/pktdump.h"
#include "net/gnrc/netapi.h"

#include "timex.h"
#include "utlist.h"
#include "ztimer.h"

#define DEBUG_ENABLE (1)
#include "debug.h"

/* --- Static destination L2 address (edit to your target) --- */
/* Example EUI-64 (8 bytes). If your netif uses short addr, use 2 bytes instead. */
static const uint8_t DST_L2_ADDR[] = { 0xA6, 0xE3, 0xA1, 0x8D, 0x61, 0x1B, 0x6F, 0x91 };
static const size_t DST_L2_LEN = sizeof(DST_L2_ADDR);

/* ------------------------------------------------------------------------- */
/* UDP burstiness periodic metrics                                            */
/* ------------------------------------------------------------------------- */

#ifndef UDP_METRIC_STACKSIZE
#define UDP_METRIC_STACKSIZE   (THREAD_STACKSIZE_DEFAULT + 1024)
#endif

#ifndef UDP_METRIC_PRIO
#define UDP_METRIC_PRIO        (THREAD_PRIORITY_MAIN - 1)
#endif

static char _udp_metric_stack[UDP_METRIC_STACKSIZE];
static kernel_pid_t _udp_metric_pid = KERNEL_PID_UNDEF;
static uint32_t _udp_metric_period_ms = 1000U;

typedef struct {
    uint32_t iat_count;       /* number of inter-generation samples in window */
    uint64_t iat_sum_ms;      /* sum(iat_ms) */
    uint64_t iat_sq_sum_ms;   /* sum(iat_ms^2) */
    uint32_t last_gen_ts_ms;  /* last packet generation timestamp */
    bool have_last_gen;       /* whether last_gen_ts_ms is valid */
} udp_metric_window_t;

static udp_metric_window_t _udp_metric_win;

static inline uint32_t _udp_metrics_now_ms(void)
{
    return (uint32_t)ztimer_now(ZTIMER_MSEC);
}

static void _udp_metric_reset_window_keep_last(void)
{
    _udp_metric_win.iat_count = 0U;
    _udp_metric_win.iat_sum_ms = 0U;
    _udp_metric_win.iat_sq_sum_ms = 0U;
    /* keep last_gen_ts_ms and have_last_gen across windows */
}

static void _udp_metric_on_generate(void)
{
    uint32_t now = _udp_metrics_now_ms();
    unsigned state = irq_disable();

    if (_udp_metric_win.have_last_gen) {
        uint32_t iat_ms = now - _udp_metric_win.last_gen_ts_ms;
        _udp_metric_win.iat_count++;
        _udp_metric_win.iat_sum_ms += iat_ms;
        _udp_metric_win.iat_sq_sum_ms += ((uint64_t)iat_ms * (uint64_t)iat_ms);
    }

    _udp_metric_win.last_gen_ts_ms = now;
    _udp_metric_win.have_last_gen = true;

    irq_restore(state);
}

/*
 * Burstiness in [0,1]:
 *
 * B = (n * sum(iat^2) - (sum(iat))^2) / (n * sum(iat^2))
 *
 * - 0   => perfectly periodic intervals
 * - ~1  => highly bursty / highly variable intervals
 */
static uint16_t _udp_metric_burstiness_x1000(uint32_t n, uint64_t sum, uint64_t sq_sum)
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

static void _udp_metric_print_window(void)
{
    uint32_t n;
    uint64_t sum;
    uint64_t sq_sum;
    uint16_t burstiness_x1000;

    unsigned state = irq_disable();
    n = _udp_metric_win.iat_count;
    sum = _udp_metric_win.iat_sum_ms;
    sq_sum = _udp_metric_win.iat_sq_sum_ms;
    _udp_metric_reset_window_keep_last();
    irq_restore(state);

    burstiness_x1000 = _udp_metric_burstiness_x1000(n, sum, sq_sum);

    /* print only burstiness */
    printf("UDP_METRICS,%u.%03u\n",
           (unsigned)(burstiness_x1000 / 1000U),
           (unsigned)(burstiness_x1000 % 1000U));
}

static void *_udp_metric_thread(void *arg)
{
    (void)arg;

    puts("[UDP]: columns=burstiness");

    while (1) {
        ztimer_sleep(ZTIMER_MSEC, _udp_metric_period_ms);
        _udp_metric_print_window();
    }

    return NULL;
}

void udp_metrics_init(uint32_t period_ms)
{
    _udp_metric_period_ms = (period_ms == 0U) ? 1000U : period_ms;

    if (_udp_metric_pid != KERNEL_PID_UNDEF) {
        return;
    }

    memset(&_udp_metric_win, 0, sizeof(_udp_metric_win));

    _udp_metric_pid = thread_create(_udp_metric_stack, sizeof(_udp_metric_stack),
                                    UDP_METRIC_PRIO, THREAD_CREATE_STACKTEST,
                                    _udp_metric_thread, NULL, "udp_metrics");
}

/* ------------------------------------------------------------------------- */

static int send_l2_now(kernel_pid_t if_pid, const void *data, size_t len)
{
    gnrc_netif_t *netif = gnrc_netif_get_by_pid(if_pid);
    if (!netif) {
        return -ENODEV;
    }

    if (DST_L2_LEN != netif->l2addr_len) {
        return -EINVAL;
    }

    gnrc_pktsnip_t *payload = gnrc_pktbuf_add(NULL, data, len, GNRC_NETTYPE_UNDEF);
    if (!payload) {
        return -ENOMEM;
    }

    gnrc_pktsnip_t *l2hdr = gnrc_netif_hdr_build(netif->l2addr, netif->l2addr_len,
                                                 DST_L2_ADDR, DST_L2_LEN);
    if (!l2hdr) {
        gnrc_pktbuf_release(payload);
        return -ENOMEM;
    }

    gnrc_netif_hdr_set_netif(l2hdr->data, netif);

    gnrc_pktsnip_t *pkt = gnrc_pkt_prepend(payload, l2hdr);

    int res = gnrc_netapi_send(netif->pid, pkt);
    if (res < 0) {
        gnrc_pktbuf_release(pkt);
        return res;
    }

    return 0;
}

static gnrc_netreg_entry_t server = GNRC_NETREG_ENTRY_INIT_PID(GNRC_NETREG_DEMUX_CTX_ALL,
                                                               KERNEL_PID_UNDEF);

static void send(char *addr_str, char *port_str, char *data, unsigned int num,
                 unsigned int delay)
{
    gnrc_netif_t *netif = NULL;
    char *iface;
    uint16_t port;
    ipv6_addr_t addr;

    /* get interface, if available */
    iface = ipv6_addr_split_iface(addr_str);
    if ((!iface) && (gnrc_netif_numof() == 1)) {
        netif = gnrc_netif_iter(NULL);
    }
    else if (iface) {
        netif = gnrc_netif_get_by_pid(atoi(iface));
    }

    /* parse destination address */
    if (ipv6_addr_from_str(&addr, addr_str) == NULL) {
        puts("Error: unable to parse destination address");
        return;
    }

    /* parse port */
    port = (uint16_t)atoi(port_str);
    if (port == 0) {
        puts("Error: unable to parse destination port");
        return;
    }

    for (unsigned int i = 0; i < num; i++) {
        gnrc_pktsnip_t *payload, *udp, *ip;

        /* generation hook for UDP burstiness metrics */
        _udp_metric_on_generate();

        /* allocate payload */
        payload = gnrc_pktbuf_add(NULL, data, strlen(data), GNRC_NETTYPE_UNDEF);
        if (payload == NULL) {
            puts("Error: unable to copy data to packet buffer");
            return;
        }

        /* allocate UDP header, set source port := destination port */
        udp = gnrc_udp_hdr_build(payload, port, port);
        if (udp == NULL) {
            puts("Error: unable to allocate UDP header");
            gnrc_pktbuf_release(payload);
            return;
        }

        /* allocate IPv6 header */
        ip = gnrc_ipv6_hdr_build(udp, NULL, &addr);
        if (ip == NULL) {
            puts("Error: unable to allocate IPv6 header");
            gnrc_pktbuf_release(udp);
            return;
        }

        /* add netif header, if interface was given */
        if (netif != NULL) {
            gnrc_pktsnip_t *netif_hdr = gnrc_netif_hdr_build(NULL, 0, NULL, 0);
            if (netif_hdr == NULL) {
                puts("Error: unable to allocate netif header");
                gnrc_pktbuf_release(ip);
                return;
            }

            gnrc_netif_hdr_set_netif(netif_hdr->data, netif);
            ip = gnrc_pkt_prepend(ip, netif_hdr);
            if (ip == NULL) {
                puts("Error: unable to prepend netif header");
                return;
            }
        }

        if (!gnrc_netapi_dispatch_send(GNRC_NETTYPE_UDP, GNRC_NETREG_DEMUX_CTX_ALL, ip)) {
            puts("Error: unable to locate UDP thread");
            gnrc_pktbuf_release(ip);
            return;
        }

        /*
         * Original behavior kept:
         * delay is interpreted here as seconds because we sleep 1000 * delay in MSEC.
         */
        ztimer_sleep(ZTIMER_MSEC, 1000U * delay);
    }
}

static void start_server(char *port_str)
{
    uint16_t port;

    /* check if server is already running */
    if (server.target.pid != KERNEL_PID_UNDEF) {
        printf("Error: server already running on port %" PRIu32 "\n",
               server.demux_ctx);
        return;
    }

    /* parse port */
    port = (uint16_t)atoi(port_str);
    if (port == 0) {
        puts("Error: invalid port specified");
        return;
    }

    /* start server (which means registering pktdump for the chosen port) */
    server.target.pid = gnrc_pktdump_pid;
    server.demux_ctx = (uint32_t)port;
    gnrc_netreg_register(GNRC_NETTYPE_UDP, &server);
    DEBUG("Success: started UDP server on port %" PRIu16 "\n", port);
}

static void stop_server(void)
{
    /* check if server is running at all */
    if (server.target.pid == KERNEL_PID_UNDEF) {
        puts("Error: server was not running\n");
        return;
    }

    /* stop server */
    gnrc_netreg_unregister(GNRC_NETTYPE_UDP, &server);
    server.target.pid = KERNEL_PID_UNDEF;
    puts("Success: stopped UDP server");
}

static void send_burst_repeat(char *addr_str, char *port_str, char *data,
                              uint32_t t0_ms, uint32_t num_pkts,
                              uint32_t interval_ms, uint32_t period_ms)
{
    if (num_pkts == 0U) {
        return;
    }

    if (interval_ms == 0U) {
        interval_ms = 1U;
    }

    uint32_t now = ztimer_now(ZTIMER_MSEC);
    uint32_t start_ts = now + t0_ms;

    DEBUG("Info: burst transmit init: t0=%" PRIu32 " ms, num=%" PRIu32
          ", interval=%" PRIu32 " ms, period=%" PRIu32 " ms\n",
          t0_ms, num_pkts, interval_ms, period_ms);

    while (1) {
        now = ztimer_now(ZTIMER_MSEC);
        if ((int32_t)(start_ts - now) > 0) {
            ztimer_sleep(ZTIMER_MSEC, start_ts - now);
        }

        uint32_t last_wakeup = ztimer_now(ZTIMER_MSEC);
        for (uint32_t i = 0; i < num_pkts; i++) {
            send(addr_str, port_str, data, 1, 0);
            if ((i + 1U) < num_pkts) {
                ztimer_periodic_wakeup(ZTIMER_MSEC, &last_wakeup, interval_ms);
            }
        }

        DEBUG("Info: burst complete.\n");

        if (period_ms == 0U) {
            break;
        }

        start_ts += period_ms;
    }
}

static void send_window_repeat(char *addr_str, char *port_str, char *data,
                               uint32_t t0_ms, uint32_t T_ms, uint32_t I_ms,
                               uint32_t window_ms)
{
    if (I_ms == 0U) {
        I_ms = 1U;
    }

    if (window_ms && (T_ms > window_ms)) {
        printf("Warn: T_ms (%" PRIu32 ") > window_ms (%" PRIu32
               "). Windows will overlap or leave no idle time.\n",
               T_ms, window_ms);
    }

    uint32_t now = ztimer_now(ZTIMER_MSEC);
    uint32_t start_ts = now + t0_ms;

    DEBUG("Info: windowed transmit init: t0=%" PRIu32 " ms, T=%" PRIu32
          " ms, I=%" PRIu32 " ms, window=%" PRIu32 " ms\n",
          t0_ms, T_ms, I_ms, window_ms);

    while (1) {
        /* Sleep until this window's start */
        now = ztimer_now(ZTIMER_MSEC);
        if ((int32_t)(start_ts - now) > 0) {
            ztimer_sleep(ZTIMER_MSEC, start_ts - now);
        }

        /* Run the transmit window [start_ts, start_ts + T_ms) */
        uint32_t end_ts = start_ts + T_ms;
        uint32_t last_wakeup = ztimer_now(ZTIMER_MSEC);

        while ((int32_t)(ztimer_now(ZTIMER_MSEC) - end_ts) < 0) {
            send(addr_str, port_str, data, 1, 0);
            ztimer_periodic_wakeup(ZTIMER_MSEC, &last_wakeup, I_ms);
        }

        DEBUG("Info: window complete.\n");

        if (window_ms == 0U) {
            break;
        }

        start_ts += window_ms;
    }
}

int udp_cmd(int argc, char **argv)
{
    if (argc < 2) {
        DEBUG("usage: %s [send|server]\n", argv[0]);
        return 1;
    }

    if (strcmp(argv[1], "burst") == 0) {
        if (argc < 9) {
            DEBUG("usage: %s burst <addr> <port> <data> <t0_ms> <num_pkts> <interval_ms> <period_ms>\n",
                  argv[0]);
            return 1;
        }

        uint32_t t0_ms       = (uint32_t)atoi(argv[5]);
        uint32_t num_pkts    = (uint32_t)atoi(argv[6]);
        uint32_t interval_ms = (uint32_t)atoi(argv[7]);
        uint32_t period_ms   = (uint32_t)atoi(argv[8]); /* 0 = one-shot */

        send_burst_repeat(argv[2], argv[3], argv[4], t0_ms, num_pkts, interval_ms, period_ms);
        return 0;
    }

    if (strcmp(argv[1], "window") == 0) {
        if (argc < 9) {
            DEBUG("usage: %s window <addr> <port> <data> <t0_ms> <T_ms> <I_ms> <window_ms>\n",
                  argv[0]);
            return 1;
        }

        uint32_t t0_ms      = (uint32_t)atoi(argv[5]);
        uint32_t T_ms       = (uint32_t)atoi(argv[6]);
        uint32_t I_ms       = (uint32_t)atoi(argv[7]);
        uint32_t window_ms  = (uint32_t)atoi(argv[8]); /* 0 = one-shot */

        send_window_repeat(argv[2], argv[3], argv[4], t0_ms, T_ms, I_ms, window_ms);
        return 0;
    }

    if (strcmp(argv[1], "send") == 0) {
        uint32_t num = 1U;
        uint32_t delay = 1U;   /* original behavior kept: seconds */

        if (argc < 5) {
            printf("usage: %s send <addr> <port> <data> [<num> [<delay_sec>]]\n",
                   argv[0]);
            return 1;
        }

        if (argc > 5) {
            num = (uint32_t)atoi(argv[5]);
        }
        if (argc > 6) {
            delay = (uint32_t)atoi(argv[6]);
        }

        send(argv[2], argv[3], argv[4], num, delay);
    }

    else if (strcmp(argv[1], "server") == 0) {
        if (argc < 3) {
            printf("usage: %s server [start|stop]\n", argv[0]);
            return 1;
        }

        if (strcmp(argv[2], "start") == 0) {
            if (argc < 4) {
                printf("usage %s server start <port>\n", argv[0]);
                return 1;
            }
            start_server(argv[3]);
        }
        else if (strcmp(argv[2], "stop") == 0) {
            stop_server();
        }
        else {
            puts("error: invalid command");
        }
    }

    else if (strcmp(argv[1], "loop") == 0) {
        uint32_t num = 1U;
        uint32_t delay = 1U;

        if (argc < 4) {
            printf("usage: %s loop <addr> <port> [<num> [<delay in sec>]]\n",
                   argv[0]);
            return 1;
        }

        if (argc > 4) {
            num = (uint32_t)atoi(argv[4]);
        }
        if (argc > 5) {
            delay = (uint32_t)atoi(argv[5]);
        }

        send(argv[2], argv[3], "text", num, delay);
    }

    else if (strcmp(argv[1], "l2send") == 0) {
        if (argc < 4) {
            puts("usage: udp l2send <if_pid> <data> [<num> [<delay_ms>]]");
            return 1;
        }

        kernel_pid_t if_pid = (kernel_pid_t)atoi(argv[2]);
        const char *data = argv[3];

        unsigned num = 1U;
        unsigned delay_ms = 0U;

        if (argc > 4) {
            num = (unsigned)atoi(argv[4]);
        }
        if (argc > 5) {
            delay_ms = (unsigned)atoi(argv[5]);
        }

        for (unsigned i = 0; i < num; i++) {
            int rc = send_l2_now(if_pid, data, strlen(data));
            if (rc < 0) {
                printf("l2send failed: %d\n", rc);
                return 1;
            }
            if (delay_ms) {
                ztimer_sleep(ZTIMER_MSEC, delay_ms);
            }
        }
        return 0;
    }

    else {
        puts("error: invalid command");
    }

    return 0;
}
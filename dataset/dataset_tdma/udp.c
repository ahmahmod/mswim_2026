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
#include <inttypes.h>

#include "net/gnrc.h"
#include "net/gnrc/ipv6.h"
#include "net/gnrc/netif.h"
#include "net/gnrc/netif/hdr.h"
#include "net/gnrc/udp.h"
#include "net/gnrc/pktdump.h"
#include "timex.h"
#include "utlist.h"
#include "ztimer.h"

#include <errno.h>
#include "net/gnrc/netapi.h"
#include "net/gnrc/netif.h"
#include "net/gnrc/netif/hdr.h"

#define DEBUG_ENABLE (1)
#include "debug.h"

/* --- Static destination L2 address (edit to your target) --- */
/* Example EUI-64 (8 bytes). If your netif uses short addr, use 2 bytes instead. */
static const uint8_t DST_L2_ADDR[] = { 0xA6, 0xE3, 0xA1, 0x8D, 0x61, 0x1B, 0x6F, 0x91 };
static const size_t  DST_L2_LEN    = sizeof(DST_L2_ADDR);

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
    else if (iface){
        netif = gnrc_netif_get_by_pid(atoi(iface));
    }
    /* parse destination address */
    if (ipv6_addr_from_str(&addr, addr_str) == NULL) {
        puts("Error: unable to parse destination address");
        return;
    }
    /* parse port */
    port = atoi(port_str);
    if (port == 0) {
        puts("Error: unable to parse destination port");
        return;
    }

    for (unsigned int i = 0; i < num; i++) {
        gnrc_pktsnip_t *payload, *udp, *ip;
        // unsigned payload_size;
        /* allocate payload */
        payload = gnrc_pktbuf_add(NULL, data, strlen(data), GNRC_NETTYPE_UNDEF);
        if (payload == NULL) {
            puts("Error: unable to copy data to packet buffer");
            return;
        }
        /* store size for output */
        // payload_size = (unsigned)payload->size;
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

            gnrc_netif_hdr_set_netif(netif_hdr->data, netif);
            ip = gnrc_pkt_prepend(ip, netif_hdr);
        }
        if (!gnrc_netapi_dispatch_send(GNRC_NETTYPE_UDP, GNRC_NETREG_DEMUX_CTX_ALL, ip)) {
            puts("Error: unable to locate UDP thread");
            gnrc_pktbuf_release(ip);
            return;
        }

        /* access to `payload` was implicitly given up with the send operation above
         * => use temporary variable for output */
        // DEBUG("Success: sent %u byte(s) to [%s]:%u -- num: %u\n", payload_size, addr_str, port,i);
        ztimer_sleep(ZTIMER_MSEC, 1000*delay);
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
    port = atoi(port_str);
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
    if (num_pkts == 0) {
        return;
    }

    if (interval_ms == 0) {
        interval_ms = 1;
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
        // for (uint32_t i = 0; i < num_pkts; i++) {
        //     send(addr_str, port_str, data, 1, 0);
        //     if ((i + 1U) < num_pkts) {
        //         ztimer_sleep(ZTIMER_MSEC, interval_ms);
        //     }
        // }

        DEBUG("Info: burst complete.\n");

        if (period_ms == 0) {
            break;
        }

        start_ts += period_ms;
    }
}

/* --- NEW/UPDATED: windowed transmission with optional repetition --- */
static void send_window_repeat(char *addr_str, char *port_str, char *data,
                               uint32_t t0_ms, uint32_t T_ms, uint32_t I_ms,
                               uint32_t window_ms)
{
    if (I_ms == 0) {
        I_ms = 1; /* avoid zero period; 1 ms minimum */
    }

    if (window_ms && (T_ms > window_ms)) {
        printf("Warn: T_ms (%" PRIu32 ") > window_ms (%" PRIu32
               "). Windows will overlap or leave no idle time.\n", T_ms, window_ms);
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
            /* One packet per tick */
            send(addr_str, port_str, data, 1, 0);
            ztimer_periodic_wakeup(ZTIMER_MSEC, &last_wakeup, I_ms);
        }

        DEBUG("Info: window complete.");

        /* One-shot? */
        if (window_ms == 0) {
            break;
        }

        /* Schedule next window start by adding window period */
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
            DEBUG("usage: %s burst <addr> <port> <data> <t0_ms> <num_pkts> <interval_ms> <period_ms>\n", argv[0]);
            return 1;
        }
        uint32_t t0_ms      = (uint32_t)atoi(argv[5]);
        uint32_t num_pkts   = (uint32_t)atoi(argv[6]);
        uint32_t interval_ms = (uint32_t)atoi(argv[7]);
        uint32_t period_ms  = (uint32_t)atoi(argv[8]); /* 0 = one-shot */
        send_burst_repeat(argv[2], argv[3], argv[4], t0_ms, num_pkts, interval_ms, period_ms);
        return 0;
    }

    /* --- NEW: 'window' subcommand --- */
    if (strcmp(argv[1], "window") == 0) {
        if (argc < 9) {
            DEBUG("usage: %s window <addr> <port> <data> <t0_ms> <T_ms> <I_ms> <window_ms>\n", argv[0]);
            return 1;
        }
        uint32_t t0_ms     = (uint32_t)atoi(argv[5]);
        uint32_t T_ms      = (uint32_t)atoi(argv[6]);
        uint32_t I_ms      = (uint32_t)atoi(argv[7]);
        uint32_t window_ms = (uint32_t)atoi(argv[8]); /* 0 = one-shot */
        send_window_repeat(argv[2], argv[3], argv[4], t0_ms, T_ms, I_ms, window_ms);
        return 0;
    }

    if (strcmp(argv[1], "send") == 0) {
        uint32_t num = 1;
        //delay in seconds
        uint32_t delay = 1;
        if (argc < 5) {
            printf("usage: %s send <addr> <port> <data> [<num> [<delay in us>]]\n",
                   argv[0]);
            return 1;
        }
        if (argc > 5) {
            num = atoi(argv[5]);
        }
        if (argc > 6) {
            delay = atoi(argv[6]);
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
            printf("error: invalid command");
        }
    }

    else if (strcmp(argv[1], "loop") == 0) {
        uint32_t num = 1;
        uint32_t delay = 1;
        if (argc < 4) {
            printf("usage: %s loop <addr> <port> [<num> [<delay in sec>]]\n",
                   argv[0]);
            return 1;
        }
        if (argc > 4) {
            num = atoi(argv[4]);
        }
        if (argc > 5) {
            delay = atoi(argv[5]);
        }

	    send(argv[2], argv[3], "text", num, delay);
        /*int count=2000;
        //uint32_t period = argv[4] * 1000000;
        //uint32_t last_wakeup = ztimer_now(ZTIMER_USEC);
        while(count!=0){
            //ztimer_periodic_wakeup(ZTIMER_USEC, &last_wakeup, period);
            send(argv[2], argv[3], "text", num, delay);
            count--;
        } */
        
    }
    else if (strcmp(argv[1], "l2send") == 0) {
        if (argc < 4) {
            puts("usage: udp l2send <if_pid> <data> [<num> [<delay_ms>]]");
            return 1;
        }

        kernel_pid_t if_pid = (kernel_pid_t)atoi(argv[2]);
        const char *data    = argv[3];

        unsigned num = 1;
        unsigned delay_ms = 0;

        if (argc > 4) num = (unsigned)atoi(argv[4]);
        if (argc > 5) delay_ms = (unsigned)atoi(argv[5]);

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

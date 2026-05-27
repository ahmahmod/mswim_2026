/*
 * Copyright (C) 2015 Freie Universität Berlin
 *
 * This file is subject to the terms and conditions of the GNU Lesser
 * General Public License v2.1. See the file LICENSE in the top level
 * directory for more details.
 */

/**
 * @ingroup     net_gnrc_pktdump
 * @{
 *
 * @file
 * @brief       Generic module to dump packages received via netapi to STDOUT
 *
 * @author      Hauke Petersen <hauke.petersen@fu-berlin.de>
 *
 * @}
 */

#include <inttypes.h>
#include <stdio.h>
#include <string.h>
#include <ctype.h>
#include <stdlib.h>

#include <errno.h>
#include "byteorder.h"
#include "thread.h"
#include "msg.h"
#include "net/gnrc/pktdump.h"
#include "net/gnrc.h"
#include "net/icmpv6.h"
#include "net/ipv6/addr.h"
#include "net/ipv6/hdr.h"
#include "net/tcp.h"
#include "net/udp.h"
#include "net/sixlowpan.h"
#include "od.h"


#define PDR_COUNTER_ENABLED (1)
/**
 * @brief   PID of the pktdump thread
 */
kernel_pid_t gnrc_pktdump_pid = KERNEL_PID_UNDEF;

/**
 * @brief   Stack for the pktdump thread
 */
static char _stack[GNRC_PKTDUMP_STACKSIZE];

static void _dump_snip(gnrc_pktsnip_t *pkt)
{
    size_t hdr_len = 0;

    switch (pkt->type) {
        case GNRC_NETTYPE_NETIF:
            printf("NETTYPE_NETIF (%i)\n", pkt->type);
            if (IS_USED(MODULE_GNRC_NETIF_HDR)) {
                gnrc_netif_hdr_print(pkt->data);
                hdr_len = pkt->size;
            }
            break;
        case GNRC_NETTYPE_UNDEF:
            printf("NETTYPE_UNDEF (%i)\n", pkt->type);
            break;
#if IS_USED(MODULE_GNRC_NETTYPE_SIXLOWPAN)
        case GNRC_NETTYPE_SIXLOWPAN:
            printf("NETTYPE_SIXLOWPAN (%i)\n", pkt->type);
            if (IS_USED(MODULE_SIXLOWPAN)) {
                sixlowpan_print(pkt->data, pkt->size);
                hdr_len = pkt->size;
            }
            break;
#endif  /* IS_USED(MODULE_GNRC_NETTYPE_SIXLOWPAN) */
#if IS_USED(MODULE_GNRC_NETTYPE_IPV6)
        case GNRC_NETTYPE_IPV6:
            printf("NETTYPE_IPV6 (%i)\n", pkt->type);
            if (IS_USED(MODULE_IPV6_HDR)) {
                ipv6_hdr_print(pkt->data);
                hdr_len = sizeof(ipv6_hdr_t);
            }
            break;
#endif  /* IS_USED(MODULE_GNRC_NETTYPE_IPV6) */
#if IS_USED(MODULE_GNRC_NETTYPE_IPV6_EXT)
        case GNRC_NETTYPE_IPV6_EXT:
            printf("NETTYPE_IPV6_EXT (%i)\n", pkt->type);
            break;
#endif  /* IS_USED(MODULE_GNRC_NETTYPE_IPV6_EXT) */
#if IS_USED(MODULE_GNRC_NETTYPE_ICMPV6)
        case GNRC_NETTYPE_ICMPV6:
            printf("NETTYPE_ICMPV6 (%i)\n", pkt->type);
            if (IS_USED(MODULE_ICMPV6)) {
                icmpv6_hdr_print(pkt->data);
                hdr_len = sizeof(icmpv6_hdr_t);
            }
            break;
#endif  /* IS_USED(MODULE_GNRC_NETTYPE_ICMPV6) */
#if IS_USED(MODULE_GNRC_NETTYPE_TCP)
        case GNRC_NETTYPE_TCP:
            printf("NETTYPE_TCP (%i)\n", pkt->type);
            if (IS_USED(MODULE_TCP)) {
                tcp_hdr_print(pkt->data);
                hdr_len = sizeof(tcp_hdr_t);
            }
            break;
#endif  /* IS_USED(MODULE_GNRC_NETTYPE_TCP) */
#if IS_USED(MODULE_GNRC_NETTYPE_UDP)
        case GNRC_NETTYPE_UDP:
            printf("NETTYPE_UDP (%i)\n", pkt->type);
            if (IS_USED(MODULE_UDP)) {
                udp_hdr_print(pkt->data);
                hdr_len = sizeof(udp_hdr_t);
            }
            break;
#endif  /* IS_USED(MODULE_GNRC_NETTYPE_UDP) */
#if IS_USED(MODULE_GNRC_NETTYPE_CCN)
        case GNRC_NETTYPE_CCN_CHUNK:
            printf("GNRC_NETTYPE_CCN_CHUNK (%i)\n", pkt->type);
            printf("Content is: %.*s\n", (int)pkt->size, (char*)pkt->data);
            hdr_len = pkt->size;
            break;
#endif  /* IS_USED(MODULE_GNRC_NETTYPE_CCN) */
#if IS_USED(MODULE_GNRC_NETTYPE_NDN)
    case GNRC_NETTYPE_NDN:
            printf("NETTYPE_NDN (%i)\n", pkt->type);
        break;
#endif  /* IS_USED(MODULE_GNRC_NETTYPE_NDN) */
#if IS_USED(MODULE_GNRC_NETTYPE_LORAWAN)
    case GNRC_NETTYPE_LORAWAN:
            printf("NETTYPE_LORAWAN (%i)\n", pkt->type);
        break;
#endif  /* IS_USED(MODULE_GNRC_NETTYPE_LORAWAN) */
#ifdef TEST_SUITES
        case GNRC_NETTYPE_TEST:
            printf("NETTYPE_TEST (%i)\n", pkt->type);
            break;
#endif
        default:
            printf("NETTYPE_UNKNOWN (%i)\n", pkt->type);
            break;
    }
    if (hdr_len < pkt->size) {
        size_t size = pkt->size - hdr_len;

        od_hex_dump(((uint8_t *)pkt->data) + hdr_len, size, OD_WIDTH_DEFAULT);
    }
}

static void _dump(gnrc_pktsnip_t *pkt)
{
    int snips = 0;
    int size = 0;
    gnrc_pktsnip_t *snip = pkt;

    while (snip != NULL) {
        printf("~~ SNIP %2i - size: %3u byte, type: ", snips,
               (unsigned int)snip->size);
        _dump_snip(snip);
        ++snips;
        size += snip->size;
        snip = snip->next;
    }

    printf("~~ PKT    - %2i snips, total size: %3i byte\n", snips, size);
    gnrc_pktbuf_release(pkt);
}


/* -------------------------------------------------------------------------- */
/* UDP seq-number counting (per seq -> rx count)                              */
/* -------------------------------------------------------------------------- */

#ifndef PKTDUMP_SEQ_TABLE_SIZE
#define PKTDUMP_SEQ_TABLE_SIZE      (256U)   /* max distinct seq tracked */
#endif

/* If you know how many senders transmit each seq, set this to compute PDR.
 * Example: 10 senders => expected 10 packets per seq.
 * Leave as 0 to disable PDR printing.
 */
#ifndef PKTDUMP_SEQ_EXPECTED_PER_SEQ
#define PKTDUMP_SEQ_EXPECTED_PER_SEQ (0U)
#endif

typedef struct {
    uint32_t seq;
    uint32_t cnt;
    uint8_t  used;
} _seq_entry_t;

static _seq_entry_t _seq_tbl[PKTDUMP_SEQ_TABLE_SIZE];
static unsigned _seq_rr = 0; /* round-robin overwrite index when table is full */

static bool _parse_seq_from_payload(const uint8_t *buf, size_t len, uint32_t *seq_out)
{
    if (!buf || !seq_out || (len == 0)) {
        return false;
    }

    /* 1) Try ASCII: find first digit, parse decimal */
    {
        size_t i = 0;
        while (i < len && !isdigit((unsigned char)buf[i])) {
            i++;
        }
        if (i < len) {
            /* Copy a small window into a NUL-terminated buffer for strtoul */
            char tmp[16];
            size_t j = 0;
            while (i < len && j < (sizeof(tmp) - 1) && isdigit((unsigned char)buf[i])) {
                tmp[j++] = (char)buf[i++];
            }
            tmp[j] = '\0';

            if (j > 0) {
                *seq_out = (uint32_t)strtoul(tmp, NULL, 10);
                return true;
            }
        }
    }

    //* 2) Try binary formats: accept 1/2/4 bytes (network order) */
    if (len == 1) {
        *seq_out = buf[0];
        return true;
    }
    if (len == 2) {
        be_uint16_t v;
        memcpy(&v, buf, sizeof(v));
        *seq_out = (uint32_t)byteorder_ntohs(v);
        return true;
    }
    if (len >= 4) {
        be_uint32_t v;
        memcpy(&v, buf, sizeof(v));
        *seq_out = (uint32_t)byteorder_ntohl(v);
        return true;
    }

    return false;
}

static void _seq_count_update_and_print(uint32_t seq)
{
    /* search existing */
    for (unsigned i = 0; i < PKTDUMP_SEQ_TABLE_SIZE; i++) {
        if (_seq_tbl[i].used && (_seq_tbl[i].seq == seq)) {
            _seq_tbl[i].cnt++;

#if (PKTDUMP_SEQ_EXPECTED_PER_SEQ > 0U)
            /* PDR in permille (‰) to keep it integer */
            uint32_t pdr_permille = (_seq_tbl[i].cnt * 1000U) / PKTDUMP_SEQ_EXPECTED_PER_SEQ;
            printf("UDP_SEQ_NUMRX_PERMILLE,%lu,%lu,%lu\n",
                   (unsigned long)seq,
                   (unsigned long)_seq_tbl[i].cnt,
                   (unsigned long)pdr_permille);
#else
            printf("UDP_SEQ_NUMRX,%lu,%lu\n",
                   (unsigned long)seq,
                   (unsigned long)_seq_tbl[i].cnt);
#endif
            return;
        }
    }

    /* new entry: find free slot */
    for (unsigned i = 0; i < PKTDUMP_SEQ_TABLE_SIZE; i++) {
        if (!_seq_tbl[i].used) {
            _seq_tbl[i].used = 1;
            _seq_tbl[i].seq = seq;
            _seq_tbl[i].cnt = 1;

#if (PKTDUMP_SEQ_EXPECTED_PER_SEQ > 0U)
            uint32_t pdr_permille = (1000U) / PKTDUMP_SEQ_EXPECTED_PER_SEQ;
            printf("UDP_SEQ_NUMRX_PERMILLE,%lu,%lu,%lu\n",
                   (unsigned long)seq,
                   (unsigned long)_seq_tbl[i].cnt,
                   (unsigned long)pdr_permille);
#else
            printf("UDP_SEQ_NUMRX,%lu,%lu\n",
                   (unsigned long)seq,
                   (unsigned long)_seq_tbl[i].cnt);
#endif
            return;
        }
    }

    /* table full: overwrite round-robin */
    _seq_tbl[_seq_rr].used = 1;
    _seq_tbl[_seq_rr].seq = seq;
    _seq_tbl[_seq_rr].cnt = 1;
    _seq_rr = (_seq_rr + 1U) % PKTDUMP_SEQ_TABLE_SIZE;

#if (PKTDUMP_SEQ_EXPECTED_PER_SEQ > 0U)
    uint32_t pdr_permille = (1000U) / PKTDUMP_SEQ_EXPECTED_PER_SEQ;
    printf("UDP_SEQ_RX,%lu,%lu,%lu\n",
           (unsigned long)seq,
           (unsigned long)1UL,
           (unsigned long)pdr_permille);
#else
    printf("UDP_SEQ_RX,%lu,%lu\n",
           (unsigned long)seq,
           (unsigned long)1UL);
#endif
}

static void _udp_seq_stats_from_pkt(gnrc_pktsnip_t *pkt)
{
    gnrc_pktsnip_t *prev = NULL;

    for (gnrc_pktsnip_t *snip = pkt; snip != NULL; prev = snip, snip = snip->next) {
        if (snip->type != GNRC_NETTYPE_UDP) {
            continue;
        }

        /* Case A: payload after UDP */
        gnrc_pktsnip_t *pl = snip->next;
        if (pl && pl->type == GNRC_NETTYPE_UNDEF && pl->size > 0) {
            uint32_t seq;
            if (_parse_seq_from_payload((const uint8_t *)pl->data, pl->size, &seq)) {
                _seq_count_update_and_print(seq);
            }
            gnrc_pktbuf_release(pkt);
            return;
        }

        /* Case B: payload before UDP (common on RX) */
        pl = prev;
        if (pl && pl->type == GNRC_NETTYPE_UNDEF && pl->size > 0) {
            uint32_t seq;
            if (_parse_seq_from_payload((const uint8_t *)pl->data, pl->size, &seq)) {
                _seq_count_update_and_print(seq);
            }
            gnrc_pktbuf_release(pkt);
            return;
        }

        /* If neither matched, don't parse anything */
        gnrc_pktbuf_release(pkt);
        return;
    }
}



static void *_eventloop(void *arg)
{
    (void)arg;
    msg_t msg, reply;
    msg_t msg_queue[GNRC_PKTDUMP_MSG_QUEUE_SIZE];

    /* setup the message queue */
    msg_init_queue(msg_queue, GNRC_PKTDUMP_MSG_QUEUE_SIZE);

    reply.content.value = (uint32_t)(-ENOTSUP);
    reply.type = GNRC_NETAPI_MSG_TYPE_ACK;

    while (1) {
        msg_receive(&msg);

        switch (msg.type) {
            case GNRC_NETAPI_MSG_TYPE_RCV:    
            #if PDR_COUNTER_ENABLED
                _udp_seq_stats_from_pkt((gnrc_pktsnip_t *)msg.content.ptr);
            #else
                puts("PKTDUMP: data received:");
                _dump(msg.content.ptr);
            #endif
                break;
            case GNRC_NETAPI_MSG_TYPE_SND:
                puts("PKTDUMP: data to send:");
                _dump(msg.content.ptr);
                break;
            case GNRC_NETAPI_MSG_TYPE_GET:
            case GNRC_NETAPI_MSG_TYPE_SET:
                msg_reply(&msg, &reply);
                break;
            default:
                puts("PKTDUMP: received something unexpected");
                break;
        }
    }

    /* never reached */
    return NULL;
}

kernel_pid_t gnrc_pktdump_init(void)
{
    if (gnrc_pktdump_pid == KERNEL_PID_UNDEF) {
        gnrc_pktdump_pid = thread_create(_stack, sizeof(_stack), GNRC_PKTDUMP_PRIO,
                             THREAD_CREATE_STACKTEST,
                             _eventloop, NULL, "pktdump");
    }
    return gnrc_pktdump_pid;
}
